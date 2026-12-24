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
import logging
import os
import secrets
import struct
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


def _content_type(suffix: str) -> str:
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif",
        ".bmp": "image/bmp",
    }.get(suffix.lower(), "application/octet-stream")


def _write_thumbnail(src: Path, dst: Path) -> None:
    """Downscale `src` into a PNG thumbnail at `dst` (best-effort, non-destructive).

    The source file is only ever read; the thumbnail is a new derived file so a
    failure can never corrupt the original artwork."""
    from PIL import Image, UnidentifiedImageError

    # Write to a unique sibling temp file, then atomically replace: a crash
    # mid-save can never leave a truncated PNG at the final thumbnail path.
    tmp = dst.with_name(f".{dst.name}.{secrets.token_hex(4)}.tmp")
    try:
        with Image.open(src) as im:
            im.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
            im.save(tmp, format="PNG", optimize=True)
        os.replace(tmp, dst)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise OSError(f"thumbnail failed for {src.name}: {exc}") from exc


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
    """Best-effort (width, height) for PNG/JPEG/GIF/WebP/BMP/AVIF bytes.

    Returns None when the bytes do not parse as an image — used to catch
    truncated/corrupt downloads before they are written to disk.
    """
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            w, h = struct.unpack(">II", data[16:24])
            return int(w), int(h)
        if data[:3] == b"GIF" and len(data) >= 10:
            w, h = struct.unpack("<HH", data[6:10])
            return int(w), int(h)
        if data[:2] == b"BM":
            if len(data) >= 26 and data[14:18] == b"\x0c\x00\x00\x00":
                w, h = struct.unpack("<HH", data[18:22])  # BITMAPCOREHEADER
                return int(w), int(h)
            if len(data) >= 26:
                w, h = struct.unpack("<ii", data[18:26])  # BITMAPINFOHEADER
                return abs(int(w)), abs(int(h))
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            fmt = data[12:16]
            if fmt == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return int(w), int(h)
            if fmt == b"VP8L" and len(data) >= 25:
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if fmt == b"VP8X" and len(data) >= 30:
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return int(w), int(h)
        if data[:2] == b"\xff\xd8" and len(data) >= 4:
            # JPEG: scan segments for a SOF marker
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    return int(w), int(h)
                length = struct.unpack(">H", data[i + 2 : i + 4])[0]
                i += 2 + length
    except (struct.error, IndexError, ValueError):
        return None
    # Formats without a header branch here (e.g. AVIF) are delegated to Pillow
    # when it can identify the bytes. Header-only test fixtures return above.
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return int(im.size[0]), int(im.size[1])
    except Exception:  # noqa: BLE001  (unidentified/truncated -> unparseable)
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
        conn.execute(
            """UPDATE digimon_image SET
                 width=COALESCE(width, ?), height=COALESCE(height, ?),
                 sha256=COALESCE(sha256, ?), content_type=COALESCE(content_type, ?),
                 fetched_at=COALESCE(fetched_at, datetime('now'))
               WHERE id=?""",
            [dims[0] if dims else None, dims[1] if dims else None,
             sha256_of(data), _content_type(p.suffix), row["id"]],
        )
        done += 1
    if commit:
        conn.commit()
    return done


def ensure_thumbnails(conn, *, force: bool = False, cache_root: Path | None = None,
                      commit: bool = True) -> tuple[int, int]:
    """Derive a local thumbnail for every downloaded main image (P0-3).

    Writes ``<cache_root>/thumbs/digi_<id>.png`` (a new derived cache file) and
    records an ``image_type='thumbnail'`` digimon_image row with dimensions,
    sha256, content type and fetch time. Also populates ``digimon.thumbnail``
    with the cache-root-RELATIVE path. Returns ``(derived, failed)`` — a failure
    is recorded with ``failure_reason`` so the quality report can surface it.
    """
    cache_root = cache_root or cache_root_for(None, conn=conn)
    thumbs_root = thumbs_dir(cache_root)
    thumbs_root.mkdir(parents=True, exist_ok=True)
    rows = conn.execute(
        """SELECT id, digimon_id, remote_url, local_path FROM digimon_image
           WHERE image_type = 'main_image' AND download_status = 'downloaded'"""
    ).fetchall()
    derived = 0
    failed = 0
    for row in rows:
        digimon_id = row["digimon_id"]
        src = resolve_cached_path(cache_root, row["local_path"])
        if src is None or not src.is_file():
            continue  # nothing to derive from; the main file is missing
        thumb_rel_path = _thumbnail_local(digimon_id)
        dst = cache_root / thumb_rel_path
        try:
            # Reuse an existing thumbnail only when it is a readable image;
            # a 0-byte / truncated file left by an interrupted older run must be
            # regenerated (otherwise it would stay "downloaded" forever).
            regenerate = force or not dst.exists()
            if not regenerate:
                try:
                    existing_ok = _image_dimensions(dst.read_bytes()) is not None
                except OSError:
                    existing_ok = False
                if not existing_ok:
                    regenerate = True
            if regenerate:
                _write_thumbnail(src, dst)
            data = dst.read_bytes()
            dims = _image_dimensions(data)
            if dims is None:
                raise OSError(f"thumbnail unreadable after write: {dst}")
            existing = conn.execute(
                "SELECT id FROM digimon_image WHERE digimon_id=? AND image_type='thumbnail'",
                [digimon_id],
            ).fetchone()
            thumb_meta = [
                digimon_id, thumb_rel_path, dims[0] if dims else None, dims[1] if dims else None,
                sha256_of(data), "image/png",
            ]
            if existing:
                conn.execute(
                    """UPDATE digimon_image SET local_path=?, width=?, height=?, sha256=?,
                       content_type=?, download_status='downloaded', failure_reason=NULL,
                       fetched_at=datetime('now')
                       WHERE id=?""",
                    [*thumb_meta[1:], existing["id"]],  # digimon_id not a column here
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
            logger.warning("thumbnail failed for digimon %d: %s", digimon_id, exc)
    if commit:
        conn.commit()
    return derived, failed


def download_all(db_path: Path, *, limit: int | None = None, force: bool = False,
                 fetcher: Fetcher | None = None, cache_root: Path | None = None) -> tuple[int, int, int]:
    """Download pending images. Returns (done, refused_by_policy, failed).

    ``force=True`` re-downloads every row (including rows already marked
    'downloaded'); without --force only non-downloaded rows are considered.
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
                # P0-1: the fetch cache belongs with THIS db, not the module default
                cache_dir=db_path.parent / ".http_cache",
                headers={"User-Agent": "DigiDex/0.1 (personal offline cache)"},
            )
        for processed, row in enumerate(rows, start=1):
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
                # existing file — only trust it if it is a valid, non-empty image
                try:
                    existing_valid = (
                        local.stat().st_size > 0
                        and _image_dimensions(local.read_bytes()) is not None
                    )
                except OSError:
                    existing_valid = False
                if existing_valid:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=?, download_status='downloaded' WHERE id=?",
                        [local_rel, row["id"]],
                    )
                    done += 1
                    if processed % 50 == 0:
                        conn.commit()
                    continue
                try:
                    local.unlink()  # stale/corrupt/unreadable partial file — re-download
                except OSError:
                    pass

            tmp = local.with_name(f".{local.name}.{secrets.token_hex(4)}.tmp")
            try:
                # Per-hop redirect validation + hard byte cap. FakeFetcher in
                # tests accepts **kwargs and returns a FetchResult directly.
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
                os.replace(tmp, local)
                conn.execute(
                    "UPDATE digimon_image SET local_path=?, sha256=?, download_status='downloaded' WHERE id=?",
                    [local_rel, sha256_of(result.content), row["id"]],
                )
                done += 1
                if done % 50 == 0:
                    logger.info("downloaded %d images", done)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                logger.warning("image download failed %s: %s", url, exc)
                conn.execute("UPDATE digimon_image SET download_status='failed' WHERE id=?", [row["id"]])
            if processed % 25 == 0:
                conn.commit()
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

        try:
            stamp_db_hash(db_path)
        except (OSError, ValueError) as exc:
            logger.warning("could not refresh manifest/report hashes after image update: %s", exc)

        if failed or refused or thumb_failed:
            logger.error(
                "image pipeline finished with %d failed, %d refused (policy) and %d thumbnail failures",
                failed, refused, thumb_failed,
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
