"""download-images: download remote digimon art into the local cache.

Images are cached under data/images/ (gitignored). We never re-distribute
third-party artwork; this script is for personal offline use only (spec §26/§57).

Fail-safe design (T8):
- Reuses the shared rate-limited/retrying/timeout Fetcher — never a separate
  raw httpx request.
- Only hosts on the allow-list are fetched; official digimon.net images (which
  docs/sources.md forbids downloading) are refused up front.
- Every file is written to a temp path, validated (HTTP 200, image/* content
  type, non-empty, parseable dimensions), then atomically replaced. A failure
  deletes the temp file, so a half-written file is never marked downloaded.
- Local filenames are collision-proof (digimon id + URL hash).
- Returns non-zero when any image failed or was skipped by policy.

Usage:
    uv run python scripts/download_images.py [--limit N] [--force]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import os
import secrets
import threading
from pathlib import Path

from pipeline.core.config import DB_PATH
from pipeline.core.images import (
    cache_root_for,
    image_cache_root,
    main_rel,
    resolve_cached_path,
    thumb_rel,
    thumbs_dir,
)
from pipeline.core.request import Fetcher
from pipeline.core.schema import connect

logger = logging.getLogger("download_images")

# Only these hosts may be fetched (digimon.net official art is off-limits per
# docs/sources.md — the adapter never stores official image URLs, and this is a
# safety net on top).
ALLOWED_IMAGE_HOSTS = ("digi-api.com", "wikimon.net")

# image/* content types we will accept and write to disk.
_ALLOWED_CONTENT_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp")

THUMB_MAX_EDGE = 128  # px
MAX_IMAGE_BYTES = 12 * 1024 * 1024  # hard cap per image download
MAX_IMAGE_EDGE = 8192  # reject implausible / decompression-bomb dimensions
MAX_IMAGE_PIXELS = 32_000_000  # per-frame pixel cap (decompression-bomb guard)
MAX_IMAGE_FRAMES = 120  # animated frame count cap
MAX_TOTAL_FRAME_PIXELS = 64_000_000  # cumulative decoded pixels across frames
ALLOWED_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "GIF", "WEBP", "AVIF", "BMP", "TIFF"})
_DECODE_LOCK = threading.Lock()
_THUMB_MANIFEST = "manifest.json"


def _content_type(suffix: str) -> str:
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif",
        ".bmp": "image/bmp",
    }.get(suffix.lower(), "application/octet-stream")


def _write_thumbnail_from_bytes(data: bytes, dst: Path, label: str) -> None:
    from PIL import Image, UnidentifiedImageError

    tmp = dst.with_name(f".{dst.name}.{secrets.token_hex(4)}.tmp")
    try:
        if _image_dimensions(data) is None:
            raise OSError(f"source image failed full decode for {label}")
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise OSError(f"unsupported image format {fmt or 'unknown'} for {label}")
            im.load()
            im.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
            im.save(tmp, format="PNG", optimize=True)
        staged = tmp.read_bytes()
        if _image_dimensions(staged) is None:
            raise OSError(f"staged thumbnail failed full decode for {label}")
        os.replace(tmp, dst)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        if isinstance(exc, OSError) and str(exc).startswith("thumbnail failed"):
            raise
        raise OSError(f"thumbnail failed for {label}: {exc}") from exc


def _write_thumbnail(src: Path, dst: Path) -> None:
    """Downscale `src` into a validated PNG thumbnail at `dst`."""
    try:
        data = src.read_bytes()
    except OSError as exc:
        raise OSError(f"thumbnail failed for {src.name}: {exc}") from exc
    _write_thumbnail_from_bytes(data, dst, src.name)


def _thumbnail_local(digimon_id: int) -> str:
    return thumb_rel(digimon_id)


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _host_of(url: str) -> str:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "").lower()


def _image_url_allowed(url: str | None) -> bool:
    """Only http(s) URLs on an allow-listed, non-private host may be fetched."""
    if not url:
        return False
    try:
        from pipeline.core.request import Fetcher

        Fetcher._check_url(url, set(ALLOWED_IMAGE_HOSTS))
        return True
    except Exception:  # noqa: BLE001  (non-http(s), private IP, unapproved host)
        return False


def _dimensions_plausible(dims: tuple[int, int] | None) -> bool:
    if dims is None:
        return False
    w, h = dims
    return 0 < w <= MAX_IMAGE_EDGE and 0 < h <= MAX_IMAGE_EDGE


def _content_type_allowed(content_type: str | None) -> bool:
    if not content_type:
        return False
    return content_type.split(";")[0].strip().lower() in _ALLOWED_CONTENT_TYPES


def _image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Fully decode image bytes and return (width, height), or None.

    Header-only parsing is NOT sufficient: a truncated file with only an IHDR
    header (or GIF/JPEG prefix) must be rejected. Pillow performs a real
    decode of every frame under explicit format/dimension/frame/pixel caps;
    ``LOAD_TRUNCATED_IMAGES`` is forced off for this decode and restored, so
    truncated data is never globally accepted and a polluted global flag
    cannot weaken validation.
    """
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    try:
        from PIL import Image, ImageFile

        with _DECODE_LOCK:
            previous = ImageFile.LOAD_TRUNCATED_IMAGES
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            try:
                with Image.open(io.BytesIO(data)) as im:
                    fmt = (im.format or "").upper()
                    if fmt not in ALLOWED_IMAGE_FORMATS:
                        return None
                    w, h = im.size
                    if not _dimensions_plausible((w, h)):
                        return None
                    if w * h > MAX_IMAGE_PIXELS:
                        return None
                    try:
                        frames = int(getattr(im, "n_frames", 1))
                    except (TypeError, ValueError):
                        return None
                    if frames < 1 or frames > MAX_IMAGE_FRAMES:
                        return None
                    if w * h * frames > MAX_TOTAL_FRAME_PIXELS:
                        return None
                    for idx in range(frames):
                        if frames > 1:
                            im.seek(idx)
                        im.load()
                    return int(w), int(h)
            finally:
                ImageFile.LOAD_TRUNCATED_IMAGES = previous
    except Exception:  # noqa: BLE001  (unidentified/truncated/corrupt -> invalid)
        return None


def _local_path(digimon_id: int, url: str) -> str:
    """Collision-proof, cache-root-RELATIVE filename (P0-1 contract):
    ``digi_<id:05d>_<sha8(url)><suffix>``. The DB stores this relative value;
    filesystem I/O prepends the resolved cache root."""
    return main_rel(digimon_id, url)


def backfill_metadata(conn, *, cache_root: Path | None = None, commit: bool = True) -> int:
    """Backfill width/height/sha256/content_type/fetched_at for every cached
    image from the file on disk (idempotent; used to enrich an already-downloaded
    cache). Returns the number of rows enriched."""
    cache_root = cache_root or cache_root_for(None, conn=conn)
    done = 0
    rows = conn.execute(
        "SELECT id, local_path FROM digimon_image WHERE download_status = 'downloaded'"
    ).fetchall()
    for row in rows:
        if not row["local_path"]:
            continue
        p = resolve_cached_path(cache_root, row["local_path"])
        if p is None or not p.is_file():
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        dims = _image_dimensions(data)
        if dims is None:
            # Content changed/corrupted on disk: mark it failed so it is
            # re-verified/re-downloaded instead of trusting stale metadata.
            conn.execute(
                "UPDATE digimon_image SET download_status='failed', failure_reason=? WHERE id=?",
                ["local main image failed full decode", row["id"]],
            )
            continue
        conn.execute(
            """UPDATE digimon_image SET
                 width=?, height=?, sha256=?, content_type=?,
                 fetched_at=COALESCE(fetched_at, datetime('now'))
               WHERE id=?""",
            [dims[0], dims[1], sha256_of(data), _content_type(p.suffix), row["id"]],
        )
        done += 1
    if commit:
        conn.commit()
    return done


def _read_thumb_manifest(thumbs_root: Path) -> tuple[dict, bool, bool]:
    """Return (items, invalid, existed). Invalid/corrupt manifests are not trusted."""
    path = thumbs_root / _THUMB_MANIFEST
    if not path.exists():
        return {}, False, False
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}, True, True
    if not isinstance(data, dict) or data.get("version") != 1 \
            or not isinstance(data.get("items"), dict):
        return {}, True, True
    items: dict[str, dict] = {}
    invalid = False
    for k, v in data["items"].items():
        if not isinstance(k, str) or not k.isdigit() or not isinstance(v, dict):
            invalid = True
            continue
        src_sha = v.get("source_sha256")
        thumb_sha = v.get("thumb_sha256")
        if not (isinstance(src_sha, str) and len(src_sha) == 64) \
                or not (isinstance(thumb_sha, str) and len(thumb_sha) == 64):
            invalid = True
            continue
        items[k] = {"source_sha256": src_sha, "thumb_sha256": thumb_sha}
    return items, invalid, True


def _write_thumb_manifest(thumbs_root: Path, items: dict[str, dict]) -> None:
    path = thumbs_root / _THUMB_MANIFEST
    tmp = path.with_name(f".{_THUMB_MANIFEST}.{secrets.token_hex(4)}.tmp")
    payload = {"version": 1, "items": items}
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), "utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def ensure_thumbnails(conn, *, force: bool = False, cache_root: Path | None = None,
                      commit: bool = True) -> tuple[int, int]:
    """Derive a local thumbnail for every downloaded main image (P0-3).

    Thumbnails are bound to the main image's content SHA-256 through a cache
    manifest (thumbs/manifest.json): when the main image content changes, its
    old thumbnail is invalidated and regenerated even if the old file still
    decodes. A manifest refresh failure is counted as a failure so the caller
    never reports overall success. Returns ``(derived, failed)``.
    """
    cache_root = cache_root or cache_root_for(None, conn=conn)
    thumbs_root = thumbs_dir(cache_root)
    thumbs_root.mkdir(parents=True, exist_ok=True)
    items, invalid_manifest, existed = _read_thumb_manifest(thumbs_root)
    manifest_dirty = invalid_manifest or not existed
    rows = conn.execute(
        """SELECT id, digimon_id, remote_url, local_path FROM digimon_image
           WHERE image_type = 'main_image' AND download_status = 'downloaded'"""
    ).fetchall()
    derived = 0
    failed = 0

    def _mark_failed(digimon_id: int, thumb_rel_path: str, exc: Exception) -> None:
        existing = conn.execute(
            "SELECT id FROM digimon_image WHERE digimon_id=? AND image_type='thumbnail'",
            [digimon_id],
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE digimon_image SET download_status='failed', failure_reason=?, "
                "fetched_at=datetime('now') WHERE id=?",
                [str(exc), existing["id"]],
            )
        else:
            conn.execute(
                """INSERT INTO digimon_image
                   (digimon_id, image_type, local_path, download_status, failure_reason, fetched_at)
                   VALUES(?, 'thumbnail', ?, 'failed', ?, datetime('now'))""",
                [digimon_id, thumb_rel_path, str(exc)],
            )

    for row in rows:
        digimon_id = row["digimon_id"]
        src = resolve_cached_path(cache_root, row["local_path"])
        if src is None or not src.is_file():
            continue  # nothing to derive from; the main file is missing
        thumb_rel_path = _thumbnail_local(digimon_id)
        dst = cache_root / thumb_rel_path
        try:
            src_data = src.read_bytes()
            src_sha = sha256_of(src_data)
            if _image_dimensions(src_data) is None:
                raise OSError(f"main image unreadable/corrupt: {src.name}")
            entry = items.get(str(digimon_id))
            regenerate = (
                force or not dst.exists() or entry is None
                or entry.get("source_sha256") != src_sha
            )
            if not regenerate:
                try:
                    current = dst.read_bytes()
                    if sha256_of(current) != entry.get("thumb_sha256") \
                            or _image_dimensions(current) is None:
                        regenerate = True
                except OSError:
                    regenerate = True
            if regenerate:
                _write_thumbnail_from_bytes(src_data, dst, src.name)
            data = dst.read_bytes()
            dims = _image_dimensions(data)
            if dims is None:
                raise OSError(f"thumbnail unreadable after write: {dst}")
            thumb_sha = sha256_of(data)
            new_entry = {"source_sha256": src_sha, "thumb_sha256": thumb_sha}
            if items.get(str(digimon_id)) != new_entry:
                items[str(digimon_id)] = new_entry
                manifest_dirty = True
            existing = conn.execute(
                "SELECT id FROM digimon_image WHERE digimon_id=? AND image_type='thumbnail'",
                [digimon_id],
            ).fetchone()
            thumb_meta = [digimon_id, thumb_rel_path, dims[0], dims[1], thumb_sha, "image/png"]
            if existing:
                conn.execute(
                    """UPDATE digimon_image SET local_path=?, width=?, height=?, sha256=?,
                       content_type=?, download_status='downloaded', failure_reason=NULL,
                       fetched_at=datetime('now')
                       WHERE id=?""",
                    [*thumb_meta[1:], existing["id"]],
                )
            else:
                conn.execute(
                    """INSERT INTO digimon_image
                       (digimon_id, image_type, local_path, width, height, sha256,
                        content_type, download_status, fetched_at)
                       VALUES(?, 'thumbnail', ?, ?, ?, ?, ?, 'downloaded', datetime('now'))""",
                    thumb_meta,
                )
            conn.execute("UPDATE digimon SET thumbnail=? WHERE id=?", [thumb_rel_path, digimon_id])
            derived += 1
        except OSError as exc:
            failed += 1
            if str(digimon_id) in items:
                items.pop(str(digimon_id), None)
                manifest_dirty = True
            _mark_failed(digimon_id, thumb_rel_path, exc)
            logger.warning("thumbnail failed for digimon %d: %s", digimon_id, exc)

    # Refresh the cache manifest; a failure here is never reported as success.
    try:
        if manifest_dirty or rows:
            _write_thumb_manifest(thumbs_root, items)
    except OSError as exc:
        failed += 1
        logger.error("thumbnail cache manifest refresh failed: %s", exc)
    if commit:
        conn.commit()
    return derived, failed


def download_all(db_path: Path, *, limit: int | None = None, force: bool = False,
                 fetcher: Fetcher | None = None, cache_root: Path | None = None) -> tuple[int, int, int]:
    """Download pending images. Returns (done, refused_by_policy, failed).

    ``force=True`` re-downloads every row (including rows already marked
    'downloaded'); without --force only non-downloaded rows are considered.

    A downloaded image is fully decoded and staged to a unique temp file; the
    previous local file is NEVER unlinked before the new bytes are validated.
    The replacement + DB update are rolled back together (old file restored,
    DB row left/marked failed) on DB or atomic-replace failure.
    """
    cache_root = cache_root or image_cache_root(db_path)
    conn = connect(db_path)
    own_fetcher = fetcher is None
    done = 0
    refused = 0
    failed = 0
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
        sql = "SELECT id, digimon_id, remote_url, local_path FROM digimon_image"
        if not force:
            sql += " WHERE download_status != 'downloaded'"
        rows = conn.execute(sql).fetchall()
        if limit:
            rows = rows[:limit]

        if fetcher is None:
            fetcher = Fetcher(
                rate_per_second=1.0,
                max_concurrency=2,
                cache_dir=db_path.parent / ".http_cache",
                headers={"User-Agent": "DigiDex/0.1 (personal offline cache)"},
            )
        for row in rows:
            url = row["remote_url"]
            if not url:
                continue
            if not _image_url_allowed(url):
                refused += 1
                conn.execute(
                    "UPDATE digimon_image SET download_status='failed' WHERE id=?",
                    [row["id"]],
                )
                logger.warning("image host not allowed (skipped): %s", url)
                continue

            local_rel = _local_path(row["digimon_id"], url)
            local = cache_root / local_rel
            if local.exists() and not force:
                try:
                    existing_data = local.read_bytes() if local.is_file() else b""
                    existing_valid = _image_dimensions(existing_data) is not None
                except OSError:
                    existing_valid = False
                if existing_valid:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=?, sha256=?, download_status='downloaded' WHERE id=?",
                        [local_rel, sha256_of(existing_data), row["id"]],
                    )
                    conn.commit()
                    done += 1
                    continue
                # Keep the old (invalid/unreadable) file until a validated
                # replacement is ready: never unlink first.

            token = secrets.token_hex(4)
            tmp = local.with_name(f".{local.name}.{token}.tmp")
            old_path = local.with_name(f".{local.name}.{token}.old")
            had_old = False
            try:
                result = fetcher.get(url, allowed_hosts=set(ALLOWED_IMAGE_HOSTS),
                                     max_redirects=5, max_bytes=MAX_IMAGE_BYTES)
                if result.status_code != 200:
                    raise OSError(f"HTTP {result.status_code}")
                if not _content_type_allowed(result.content_type):
                    raise OSError(f"unexpected content type {result.content_type}")
                if not result.content:
                    raise OSError("empty body")
                if len(result.content) > MAX_IMAGE_BYTES:
                    raise OSError(f"image exceeds {MAX_IMAGE_BYTES} bytes")
                dims = _image_dimensions(result.content)
                if not _dimensions_plausible(dims):
                    raise OSError("unparseable/truncated or implausible-dimension image")
                tmp.write_bytes(result.content)
                if local.exists() or local.is_symlink():
                    if local.is_symlink() or not local.is_file():
                        raise OSError(f"existing target is not a regular file: {local}")
                    os.replace(local, old_path)
                    had_old = True
                try:
                    os.replace(tmp, local)
                except Exception:
                    if had_old and old_path.exists():
                        os.replace(old_path, local)
                        had_old = False
                    raise
                try:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=?, sha256=?, "
                        "download_status='downloaded' WHERE id=?",
                        [local_rel, sha256_of(result.content), row["id"]],
                    )
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        if local.exists():
                            local.unlink()
                        if had_old and old_path.exists():
                            os.replace(old_path, local)
                            had_old = False
                    except OSError as restore_exc:
                        logger.error(
                            "could not restore old image after DB failure for %s: %s",
                            local, restore_exc,
                        )
                    raise
                if had_old and old_path.exists():
                    try:
                        old_path.unlink()
                    except OSError as exc:
                        logger.warning("could not remove old image backup %s: %s", old_path, exc)
                    had_old = False
                done += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                try:
                    if had_old and old_path.exists() and not local.exists():
                        os.replace(old_path, local)
                        had_old = False
                except OSError as restore_exc:
                    logger.error("could not restore old image %s: %s", local, restore_exc)
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                logger.warning("image download failed %s: %s", url, exc)
                try:
                    conn.execute(
                        "UPDATE digimon_image SET download_status='failed' WHERE id=?",
                        [row["id"]],
                    )
                    conn.commit()
                except Exception as db_exc:  # noqa: BLE001
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    logger.error("could not mark image failed for %s: %s", url, db_exc)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                if had_old and old_path.exists() and local.exists():
                    try:
                        old_path.unlink()
                    except OSError:
                        pass
        conn.commit()
    finally:
        conn.close()
        if own_fetcher and fetcher is not None:
            fetcher.close()
    logger.info("images: %d done, %d refused by policy, %d failed", done, refused, failed)
    return done, refused, failed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-thumbnails", action="store_true",
                    help="skip local thumbnail derivation (P0-3)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # mirror sync_data._resolve_db_path: DIGIDEX_DB wins over the module default
    db_path = Path(os.environ.get("DIGIDEX_DB", str(DB_PATH)))
    if not db_path.is_file():
        logger.error("database not found: %s (run sync_data.py first)", db_path)
        return 1
    cache_root = image_cache_root(db_path)

    def _pipeline() -> int:
        done, refused, failed = download_all(db_path, limit=args.limit, force=args.force,
                                             cache_root=cache_root)
        logger.info("done: %d images cached under %s", done, cache_root)

        conn = connect(db_path)
        try:
            enriched = backfill_metadata(conn, cache_root=cache_root)
            logger.info("metadata backfilled for %d cached images", enriched)
            derived = 0
            thumb_failed = 0
            if not args.no_thumbnails:
                derived, thumb_failed = ensure_thumbnails(conn, force=args.force, cache_root=cache_root)
                logger.info("thumbnails: %d derived, %d failed (%s)",
                            derived, thumb_failed, thumbs_dir(cache_root))
        finally:
            conn.close()

        # P0-2: the image pipeline modified the live DB (thumbnail rows / metadata),
        # so refresh the manifest + report hashes to describe the new bytes (the
        # sync image stage does the same; diagnose then reports full consistency).
        from pipeline.core.manifest import stamp_db_hash

        refresh_failed = False
        try:
            stamp_db_hash(db_path)
        except (OSError, ValueError) as exc:
            refresh_failed = True
            logger.error(
                "could not refresh manifest/report hashes after image update: %s", exc
            )

        if failed or refused or thumb_failed or refresh_failed:
            logger.error(
                "image pipeline finished with %d failed, %d refused (policy), "
                "%d thumbnail failures, refresh_failed=%s",
                failed, refused, thumb_failed, refresh_failed,
            )
            return 1
        logger.info("image pipeline ok: %d main + %d thumbnails under %s", done, derived, cache_root)
        return 0

    # CLI writes the live DB: serialize with sync/restore/review writers.
    from pipeline.core.lock import SyncLockError, db_lock_path, sync_lock

    try:
        with sync_lock(db_lock_path(db_path)):
            return _pipeline()
    except SyncLockError as exc:
        logger.error("another sync/restore holds the database lock: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
