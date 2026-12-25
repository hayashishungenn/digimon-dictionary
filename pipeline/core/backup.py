"""Local backup / restore / snapshot inspection (S0-2).

A backup is a timestamped directory under ``data/backups/backup-<ts>/`` that
reproduces the canonical database *plus* the runtime records needed to audit
and restore it:

- ``digidex.sqlite``          — the published database (never modified in place;
                              restore validates + atomically replaces)
- ``.sync_state.json``        — incremental sync markers
- ``.publish_manifest.json``  — the publish manifest (S0-1)
- ``reports/data-quality.{json,md}`` — quality report for the same snapshot
- ``images/``                 — optional local image cache (never committed)

Each backup carries ``backup.json`` describing itself: created_at, run_id,
snapshot date, DB SHA-256 + size, schema version, and whether images are
included. Restore validates the backup (manifest + files + hash + SQLite
integrity + schema compatibility) BEFORE touching the live DB, writes every
file to a temp path, and only then atomically replaces — a failed restore
never leaves the live database changed (S0-2).
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import BACKUP_DIR, CONFLICT_PATH, IMAGES_DIR, MANUAL_REVIEW_PATH, SYNC_STATE_PATH
from .manifest import manifest_path_for, read_manifest
from .schema import (
    SCHEMA_VERSION,
    _snapshot_facts,
    connect_readonly,
    verify_integrity,
)

logger = logging.getLogger(__name__)

BACKUP_MANIFEST = "backup.json"
IMAGES_SUBDIR = "images"
_ROLLBACK_PREFIX = ".digidex-rollback-"

# Core files, keyed by logical role -> path relative to the backup root.
CORE_FILES = {
    "database": Path("digidex.sqlite"),
    "sync_state": Path(".sync_state.json"),
    "publish_manifest": Path(".publish_manifest.json"),
    "report_json": Path("reports") / "data-quality.json",
    "report_md": Path("reports") / "data-quality.md",
    "conflicts": Path("data_conflicts.json"),
    "manual_review": Path("manual_review_queue.json"),
}


class BackupError(Exception):
    """A backup/restore failed validation; the live DB is left untouched."""


def _now_ts() -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y%m%dT%H%M%S") + f".{now.microsecond // 1000:03d}"


def _sha256(path: Path) -> str | None:
    try:
        return _hash_bytes(path.read_bytes())
    except OSError:
        return None


def _sha256_required(path: Path) -> str:
    """SHA-256 for backup creation; any read error fails closed (never null)."""
    try:
        return _hash_bytes(path.read_bytes())
    except OSError as exc:
        raise BackupError(f"cannot read {path} for SHA-256: {exc}") from exc


def _is_link_or_junction(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        is_junction = getattr(p, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def _validate_image_source_tree(root: Path) -> None:
    """Reject symlinks, junctions and non-regular entries before copying images."""
    if _is_link_or_junction(root):
        raise BackupError(f"image source is a symlink/junction; refusing: {root}")
    if not root.is_dir():
        raise BackupError(f"image source is not a directory; refusing: {root}")
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError as exc:
            raise BackupError(f"cannot scan image source {cur}: {exc}") from exc
        for ent in entries:
            p = Path(ent.path)
            if _is_link_or_junction(p):
                raise BackupError(f"symlink/junction not allowed in image source: {p}")
            try:
                if ent.is_dir(follow_symlinks=False):
                    stack.append(p)
                elif ent.is_file(follow_symlinks=False):
                    continue
                else:
                    raise BackupError(f"non-regular file in image source: {p}")
            except OSError as exc:
                raise BackupError(f"cannot inspect image source entry {p}: {exc}") from exc


def _hash_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _is_plain_int(value: Any) -> bool:
    """True for a real int (bool is an int subclass and must be rejected)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def _db_identity(db_path: Path) -> dict:
    """Strict logical identity of a SQLite database.

    Content hash alone is not enough to bind a backup's provenance: this
    captures the authoritative user_version, schema digest and row-level
    fingerprints of every key table, so a fork/rebuilt DB with the same
    version/table names/length is distinguishable. Raises BackupError on any
    read error (never returns an empty/partial identity).
    """
    try:
        conn = connect_readonly(db_path, immutable=True)
    except sqlite3.Error as exc:
        raise BackupError(f"cannot open database for identity check: {db_path}: {exc}") from exc
    try:
        facts = _snapshot_facts(conn)
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"cannot compute database identity: {db_path}: {exc}") from exc
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    if not facts.get("integrity"):
        raise BackupError(f"database failed physical identity check: {db_path}")
    key_tables = {
        t: {"rows": int(info["rows"]), "sha256": str(info["sha256"])}
        for t, info in sorted((facts.get("key_tables") or {}).items())
    }
    payload = {
        "user_version": int(facts["user_version"]),
        "schema_digest": str(facts["schema_digest"]),
        "key_tables": key_tables,
    }
    digest = _hash_bytes(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return {**payload, "digest": digest}


def _tree_digest(root: Path) -> dict:
    """Deterministic digest of a directory tree (relative path, size, sha256)."""
    entries: list[dict] = []
    total = 0
    try:
        paths = sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix())
        for p in paths:
            rel = p.relative_to(root).as_posix()
            if _is_link_or_junction(p):
                raise BackupError(f"symlink/junction not allowed in backup tree: {p}")
            if p.is_dir():
                continue
            if not p.is_file():
                raise BackupError(f"non-regular file in backup tree: {p}")
            size = p.stat().st_size
            entries.append({"path": rel, "size": size, "sha256": _hash_bytes(p.read_bytes())})
            total += size
    except BackupError:
        raise
    except OSError as exc:
        raise BackupError(f"cannot read backup tree {root}: {exc}") from exc
    digest = _hash_bytes(json.dumps(entries, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return {"digest": digest, "files": len(entries), "bytes": total, "entries": entries}


def _db_snapshot_date(db_path: Path, *, immutable: bool = False) -> str | None:
    try:
        conn = connect_readonly(db_path, immutable=immutable)
        try:
            row = conn.execute(
                "SELECT snapshot_date FROM snapshot ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return row["snapshot_date"] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _db_latest_run(db_path: Path) -> dict | None:
    """Latest sync_run row (run_id/sources/snapshot_date) of a DB, if any."""
    try:
        conn = connect_readonly(db_path, immutable=True)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if "sync_run" not in tables:
                return None
            row = conn.execute(
                "SELECT run_id, sources, snapshot_date FROM sync_run "
                "ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None
    if row is None or not row["run_id"]:
        return None
    return {
        "run_id": row["run_id"],
        "sources": [s.strip() for s in (row["sources"] or "").split(",") if s.strip()],
        "snapshot_date": row["snapshot_date"],
    }


def _user_version_strict(db_path: Path) -> int:
    try:
        conn = connect_readonly(db_path, immutable=True)
        try:
            val = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        raise BackupError(f"cannot read PRAGMA user_version from {db_path}: {exc}") from exc
    if not _is_plain_int(val) or val < 0:
        raise BackupError(f"invalid PRAGMA user_version in {db_path}: {val!r}")
    return val


def list_backups(backup_root: Path = BACKUP_DIR) -> list[Path]:
    """Existing backup directories, newest first."""
    if not backup_root.exists():
        return []
    return sorted(
        (p for p in backup_root.iterdir() if p.is_dir() and (p / BACKUP_MANIFEST).exists()),
        key=lambda p: p.name,
        reverse=True,
    )


def _consistent_db_copy(src_path: Path, dst_path: Path) -> None:
    """Copy a SQLite database through its online backup API (WAL-safe)."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(src_path))
    try:
        src.execute("PRAGMA busy_timeout = 5000")
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            dst.commit()
            # A WAL-mode source can leave the copy in WAL journal mode; make the
            # snapshot self-contained before it leaves this function.
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def _validate_db_backup(copy_path: Path, *, source_db: Path | None = None) -> bool:
    """Physical + FK + key-table validation for a copied backup DB."""
    if not verify_integrity(copy_path):
        return False
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(copy_path) + suffix).exists():
            return False
    try:
        conn = connect_readonly(copy_path, immutable=True)
        try:
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                return False
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()}
            if "digimon" not in tables:
                return False
            copy_info = (
                int(conn.execute("PRAGMA user_version").fetchone()[0]),
                int(conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0]),
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if source_db is not None:
        try:
            src = sqlite3.connect(str(source_db))
            try:
                src_info = (
                    int(src.execute("PRAGMA user_version").fetchone()[0]),
                    int(src.execute("SELECT COUNT(*) FROM digimon").fetchone()[0]),
                )
            finally:
                src.close()
        except sqlite3.Error:
            return False
        if copy_info != src_info:
            return False
    return True


def create_backup(
    *,
    db_path: Path,
    out_dir: Path | None = None,
    with_images: bool = False,
    state_path: Path = SYNC_STATE_PATH,
    manifest_path: Path | None = None,
    reports_dir: Path | None = None,
    conflicts_path: Path | None = None,
    manual_review_path: Path | None = None,
    keep: int | None = None,
    images_dir: Path | None = None,
    lock: bool = True,
) -> Path:
    """Create a backup under the same db lock the sync/restore writers use.

    Holding ``sync_lock`` around the backup API snapshot guarantees a
    consistent copy: a concurrent sync publish or review write cannot
    interleave (a lock held elsewhere fails fast as BackupError). Callers that
    already hold the lock pass ``lock=False``.
    """
    kwargs = dict(
        db_path=db_path, out_dir=out_dir, with_images=with_images,
        state_path=state_path, manifest_path=manifest_path,
        reports_dir=reports_dir, conflicts_path=conflicts_path,
        manual_review_path=manual_review_path, keep=keep,
        images_dir=images_dir,
    )
    if not lock:
        return _create_backup_locked(**kwargs)
    from .lock import SyncLockError, db_lock_path, sync_lock

    try:
        with sync_lock(db_lock_path(db_path)):
            return _create_backup_locked(**kwargs)
    except SyncLockError as exc:
        raise BackupError(f"sync in progress; cannot create backup: {exc}") from exc


def _create_backup_locked(
    *,
    db_path: Path,
    out_dir: Path | None = None,
    with_images: bool = False,
    state_path: Path = SYNC_STATE_PATH,
    manifest_path: Path | None = None,
    reports_dir: Path | None = None,
    conflicts_path: Path | None = None,
    manual_review_path: Path | None = None,
    keep: int | None = None,
    images_dir: Path | None = None,
) -> Path:
    """Create a backup in an exclusively-owned staging dir, then publish it.

    P0-1: an existing ``out_dir`` (file, symlink, empty or non-empty directory)
    is never overwritten or cleaned. All work happens in a private staging
    directory under ``backup_root``; only after every copy, digest and
    ``validate_backup`` pass is it renamed to the final unique directory. Any
    failure cleans only this call's staging directory.
    """
    from .config import REPORTS_DIR

    reports_dir = reports_dir or REPORTS_DIR
    manifest_path = manifest_path or manifest_path_for(db_path)
    conflicts_path = conflicts_path or CONFLICT_PATH
    manual_review_path = manual_review_path or MANUAL_REVIEW_PATH
    if out_dir is None:
        out_dir = BACKUP_DIR / f"backup-{_now_ts()}-{secrets.token_hex(2)}"
    out_dir = Path(out_dir)
    backup_root = out_dir.parent

    # If a previous restore crashed mid-commit, recover its complete snapshot
    # before deciding whether/how to back it up.
    _recover_interrupted_restore_locked(db_path)
    if not db_path.exists():
        raise BackupError(f"database does not exist: {db_path}")
    if out_dir.exists() or out_dir.is_symlink():
        raise BackupError(
            f"backup target already exists; refusing to overwrite or delete it: {out_dir}"
        )
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"cannot create backup root {backup_root}: {exc}") from exc
    if not backup_root.is_dir() or _is_link_or_junction(backup_root):
        raise BackupError(f"backup root is not a real directory: {backup_root}")

    try:
        work_dir = Path(tempfile.mkdtemp(prefix=f".{out_dir.name}.staging-", dir=str(backup_root)))
    except OSError as exc:
        raise BackupError(f"cannot create backup staging directory under {backup_root}: {exc}") from exc

    published = False
    try:
        (work_dir / "reports").mkdir(parents=True, exist_ok=True)

        copied: dict[str, Path] = {}
        missing: list[str] = []
        source_of = {
            "database": db_path,
            "sync_state": state_path,
            "publish_manifest": manifest_path,
            "report_json": reports_dir / "data-quality.json",
            "report_md": reports_dir / "data-quality.md",
            "conflicts": conflicts_path,
            "manual_review": manual_review_path,
        }
        for role, src in source_of.items():
            target = work_dir / CORE_FILES[role]
            if not src.exists():
                missing.append(role)
                continue
            try:
                if role == "database":
                    _consistent_db_copy(src, target)
                else:
                    shutil.copy2(src, target)
            except (OSError, sqlite3.Error) as exc:
                raise BackupError(f"backup copy failed for {role} ({src}): {exc}") from exc
            copied[role] = target

        img_root = images_dir or IMAGES_DIR
        images_digest = None
        if with_images and img_root.exists():
            _validate_image_source_tree(img_root)
            img_target = work_dir / IMAGES_SUBDIR
            try:
                shutil.copytree(img_root, img_target, symlinks=True)
            except OSError as exc:
                raise BackupError(f"image cache copy failed: {exc}") from exc
            tree = _tree_digest(img_target)
            images_digest = {
                "digest": tree["digest"], "files": tree["files"], "bytes": tree["bytes"],
            }
            includes_images = True
        else:
            includes_images = False

        db_copy = work_dir / CORE_FILES["database"]
        if "database" not in copied or not verify_integrity(db_copy) \
                or not _validate_db_backup(db_copy, source_db=db_path):
            raise BackupError(f"backed-up database failed validation: {db_copy}")

        manifest = read_manifest(manifest_path) or {}
        db_sha = _sha256_required(db_copy)
        try:
            db_size = db_copy.stat().st_size
        except OSError as exc:
            raise BackupError(f"cannot stat backup database: {exc}") from exc
        db_schema = _user_version_strict(db_copy)
        identity = _db_identity(db_copy)
        latest = _db_latest_run(db_copy)
        actual_snapshot = _db_snapshot_date(db_copy, immutable=True)
        snapshot_date = (latest or {}).get("snapshot_date") or actual_snapshot \
            or manifest.get("snapshot_date")
        run_id = (latest or {}).get("run_id") or manifest.get("run_id")
        sources = (latest or {}).get("sources")
        if not sources:
            raw_sources = manifest.get("sources")
            if isinstance(raw_sources, list):
                sources = [str(s) for s in raw_sources if isinstance(s, str) and s.strip()]
        sources = sources or []
        files_meta: dict[str, dict[str, Any]] = {}
        for role, p in copied.items():
            try:
                size = p.stat().st_size
            except OSError as exc:
                raise BackupError(f"cannot stat backup file {p}: {exc}") from exc
            files_meta[role] = {
                "path": CORE_FILES[role].as_posix(),
                "size": size,
                "sha256": _sha256_required(p),
            }
        backup_meta = {
            "backup_id": out_dir.name,
            "created_at": _now_ts(),
            "snapshot_date": snapshot_date,
            "run_id": run_id,
            "sources": sources,
            "database_sha256": db_sha,
            "database_size": db_size,
            "schema_version": db_schema,
            "logical_identity": identity,
            "includes_images": includes_images,
            "images_digest": images_digest,
            "image_stage": manifest.get("image_stage"),
            "files": files_meta,
            "missing_files": sorted(missing),
        }
        try:
            (work_dir / BACKUP_MANIFEST).write_text(
                json.dumps(backup_meta, indent=2, ensure_ascii=False), "utf-8"
            )
        except OSError as exc:
            raise BackupError(f"cannot write backup manifest: {exc}") from exc
        validate_backup(work_dir)

        # publish only after full validation; never replace an existing path
        if out_dir.exists() or out_dir.is_symlink():
            raise BackupError(
                f"backup target appeared before publish; refusing to overwrite: {out_dir}"
            )
        try:
            os.rename(work_dir, out_dir)
        except OSError as exc:
            raise BackupError(f"could not publish backup directory {out_dir}: {exc}") from exc
        published = True

        if keep is not None:
            pruned = prune_backups(backup_root, keep=keep, keep_exact=out_dir)
            if pruned:
                print(f"pruned old backups: {[p.name for p in pruned]}")
        return out_dir
    except BaseException:
        if not published and work_dir.exists() and work_dir.parent == backup_root \
                and work_dir.name.startswith(f".{out_dir.name}.staging-"):
            try:
                shutil.rmtree(work_dir)
            except OSError as cleanup_exc:
                logger.error("could not clean backup staging dir %s: %s", work_dir, cleanup_exc)
        raise


def _read_user_version(db_path: Path) -> int:
    try:
        conn = connect_readonly(db_path)
        try:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _evidence_signature(info: dict) -> str:
    """Canonical identity of a validated backup's evidence (TOCTOU binding)."""
    keep = {
        "database_sha256": info.get("database_sha256"),
        "database_size": info.get("database_size"),
        "schema_version": info.get("schema_version"),
        "snapshot_date": info.get("snapshot_date"),
        "run_id": info.get("run_id"),
        "sources": info.get("sources"),
        "logical_identity": info.get("logical_identity"),
        "includes_images": info.get("includes_images"),
        "images_digest": info.get("images_digest"),
        "files": info.get("files"),
        "missing_files": info.get("missing_files"),
    }
    return _hash_bytes(json.dumps(keep, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def prune_backups(backup_root: Path, keep: int, keep_exact: Path | None = None) -> list[Path]:
    """Delete the oldest backups beyond ``keep``; returns only paths actually removed.

    Paths are compared after ``resolve()`` so a relative backup_root and an
    absolute keep_exact referring to the same backup cannot mis-delete it.
    ``keep_exact`` is always retained; deletion failures are logged and never
    counted as removed.
    """
    if keep < 0:
        return []
    root = Path(backup_root)
    try:
        root_norm = root.resolve()
    except OSError:
        root_norm = root.absolute()
    keep_exact_path = Path(keep_exact) if keep_exact is not None else None
    keep_norm = keep_exact_path.resolve() if keep_exact_path is not None else None

    def _norm(p: Path) -> Path:
        try:
            return p.resolve()
        except OSError:
            return p.absolute()

    ordered = list_backups(root)
    seen_norms = {_norm(p) for p in ordered}
    if keep_exact_path is not None and keep_norm is not None \
            and keep_norm not in seen_norms and keep_exact_path.exists():
        ordered = [keep_exact_path, *ordered]
    victims: list[Path] = []
    if keep_exact_path is not None:
        target = max(keep, 1)
        remaining = list(ordered)
        while len(remaining) > target:
            victim = next(
                (p for p in reversed(remaining)
                 if keep_norm is None or _norm(p) != keep_norm),
                None,
            )
            if victim is None:
                break
            remaining.remove(victim)
            victims.append(victim)
    else:
        victims = ordered[keep:]
    removed: list[Path] = []
    for p in victims:
        try:
            p_norm = _norm(p)
            parent_norm = _norm(p.parent)
            if parent_norm != root_norm or (keep_norm is not None and p_norm == keep_norm) \
                    or not p.is_dir() or _is_link_or_junction(p):
                logger.error("refusing to prune unverified backup path %s", p)
                continue
            shutil.rmtree(p)
            if p.exists():
                logger.error("backup prune did not remove %s", p)
                continue
            removed.append(p)
        except OSError as exc:
            logger.error("could not prune backup %s: %s", p, exc)
    return removed


def _validate_file_entry(backup_dir: Path, role: str, entry: Any) -> None:
    rel = CORE_FILES[role]
    if not isinstance(entry, dict):
        raise BackupError(f"backup manifest files[{role!r}] must be an object")
    if entry.get("path") != rel.as_posix():
        raise BackupError(
            f"backup manifest files[{role!r}].path must be {rel.as_posix()!r}"
        )
    size = entry.get("size")
    if not _is_plain_int(size) or size < 0:
        raise BackupError(f"backup manifest files[{role!r}].size must be a non-negative int")
    if not _is_sha256(entry.get("sha256")):
        raise BackupError(f"backup manifest files[{role!r}].sha256 must be a 64-char hex digest")
    p = backup_dir / rel
    if p.is_symlink() or not p.is_file():
        raise BackupError(f"backup is missing {rel} (role={role})")
    try:
        stat = p.stat()
        actual_sha = _sha256(p)
    except OSError as exc:
        raise BackupError(f"cannot read backup file {rel}: {exc}") from exc
    if stat.st_size != size:
        raise BackupError(f"{rel} size mismatch: backup.json says {size}, actual {stat.st_size}")
    if actual_sha is None:
        raise BackupError(f"cannot hash backup file {rel}")
    if actual_sha != entry["sha256"]:
        raise BackupError(
            f"{rel} SHA-256 mismatch: backup.json says {entry['sha256']}, actual {actual_sha}"
        )


def validate_backup(backup_dir: Path) -> dict:
    """Strict validation of a backup directory; raises BackupError on any problem.

    Evidence requirements (fail-closed):
    - every core role is explicitly accounted for in ``files`` or ``missing_files``
      (an omitted role or empty hash/size never passes);
    - each recorded file matches its exact relative path, size and SHA-256, with
      no symlinks;
    - database SHA-256/size, strict int ``schema_version`` (authoritative PRAGMA
      user_version, 0 included) and logical identity must match the DB copy;
    - snapshot/run/source identity is consistent with the DB's own records;
    - a legacy/incomplete manifest is rejected (quarantine/diagnose/rebuild only).
    """
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir() or backup_dir.is_symlink():
        raise BackupError(f"not a backup directory: {backup_dir}")
    meta_path = backup_dir / BACKUP_MANIFEST
    if meta_path.is_symlink() or not meta_path.is_file():
        raise BackupError(f"not a backup (missing {BACKUP_MANIFEST}): {backup_dir}")
    try:
        meta = json.loads(meta_path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"unreadable backup manifest {meta_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise BackupError(f"invalid backup manifest (not an object): {meta_path}")

    files = meta.get("files")
    missing = meta.get("missing_files")
    if not isinstance(files, dict):
        raise BackupError("backup manifest missing valid 'files' object")
    if not isinstance(missing, list) or not all(isinstance(r, str) for r in missing):
        raise BackupError("backup manifest missing valid 'missing_files' list")
    if len(missing) != len(set(missing)):
        raise BackupError("backup manifest 'missing_files' contains duplicates")
    unknown_files = sorted(set(files) - set(CORE_FILES))
    unknown_missing = sorted(set(missing) - set(CORE_FILES))
    if unknown_files or unknown_missing:
        raise BackupError(
            f"backup manifest names unknown roles: files={unknown_files}, missing={unknown_missing}"
        )
    overlap = sorted(set(files) & set(missing))
    if overlap:
        raise BackupError(f"backup manifest records roles as both present and missing: {overlap}")
    if "database" in missing or "database" not in files:
        raise BackupError("backup manifest does not record a present database role")
    for role in CORE_FILES:
        if role in files:
            _validate_file_entry(backup_dir, role, files[role])
        elif role not in missing:
            raise BackupError(f"backup manifest does not account for role {role!r}")
        else:
            p = backup_dir / CORE_FILES[role]
            if p.exists() or p.is_symlink():
                raise BackupError(
                    f"backup manifest lists role {role!r} as missing but {CORE_FILES[role]} exists"
                )

    db_copy = backup_dir / CORE_FILES["database"]
    db_sha = _sha256(db_copy)
    declared_sha = meta.get("database_sha256")
    if not _is_sha256(declared_sha):
        raise BackupError("backup manifest database_sha256 must be a 64-char hex digest")
    if db_sha is None:
        raise BackupError(f"cannot hash backup database: {db_copy}")
    if db_sha != declared_sha:
        raise BackupError(
            f"database SHA-256 mismatch: backup.json says {declared_sha}, actual {db_sha}"
        )
    declared_size = meta.get("database_size")
    if not _is_plain_int(declared_size) or declared_size <= 0:
        raise BackupError("backup manifest database_size must be a positive integer")
    try:
        actual_size = db_copy.stat().st_size
    except OSError as exc:
        raise BackupError(f"cannot stat backup database: {exc}") from exc
    if actual_size != declared_size:
        raise BackupError(
            f"database size mismatch: backup.json says {declared_size}, actual {actual_size}"
        )
    if files["database"]["size"] != declared_size or files["database"]["sha256"] != declared_sha:
        raise BackupError("backup manifest database entry disagrees with database_sha256/size")

    schema_version = meta.get("schema_version")
    if not _is_plain_int(schema_version) or schema_version < 0:
        raise BackupError("backup manifest schema_version must be a non-negative integer")
    if schema_version > SCHEMA_VERSION:
        raise BackupError(
            f"backup schema_version {schema_version} is newer than this build "
            f"({SCHEMA_VERSION}); refusing to restore"
        )
    if not verify_integrity(db_copy):
        raise BackupError(f"backup database failed SQLite integrity_check: {db_copy}")
    try:
        _conn = connect_readonly(db_copy, immutable=True)
        try:
            actual_version = _conn.execute("PRAGMA user_version").fetchone()[0]
            if not _is_plain_int(actual_version) or actual_version != schema_version:
                raise BackupError(
                    f"backup schema_version {schema_version} does not match database "
                    f"PRAGMA user_version {actual_version!r}"
                )
            if _conn.execute("PRAGMA foreign_key_check").fetchall():
                raise BackupError(f"backup database failed foreign_key_check: {db_copy}")
            _tables = {r[0] for r in _conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()}
            if "digimon" not in _tables:
                raise BackupError(f"backup database has no digimon table: {db_copy}")
        finally:
            _conn.close()
    except BackupError:
        raise
    except sqlite3.Error as exc:
        raise BackupError(f"backup database is unreadable: {db_copy}: {exc}") from exc
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(db_copy) + suffix).exists():
            raise BackupError(f"backup database has sidecar {suffix}; not self-contained")

    actual_identity = _db_identity(db_copy)
    declared_identity = meta.get("logical_identity")
    if not isinstance(declared_identity, dict):
        raise BackupError("backup manifest missing logical_identity evidence")
    if json.dumps(declared_identity, sort_keys=True, ensure_ascii=False) != \
            json.dumps(actual_identity, sort_keys=True, ensure_ascii=False):
        raise BackupError("backup logical_identity does not match the database copy")

    snapshot_date = meta.get("snapshot_date")
    if snapshot_date is not None and (
        not isinstance(snapshot_date, str) or not snapshot_date.strip()
    ):
        raise BackupError("backup manifest snapshot_date must be a non-empty string or null")
    actual_snapshot = _db_snapshot_date(db_copy, immutable=True)
    latest = _db_latest_run(db_copy)
    latest_snap = (latest or {}).get("snapshot_date")
    sources = meta.get("sources")
    if not isinstance(sources, list) or not all(
        isinstance(x, str) and x.strip() for x in sources
    ):
        raise BackupError("backup manifest missing valid sources list")
    run_id = meta.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise BackupError("backup manifest run_id must be a non-empty string or null")

    if latest is not None:
        # DB has a latest run record: run_id must be present and match it,
        # sources must match that run's source set, and snapshot_date must match
        # the run/snapshot evidence (or both be absent).
        if not isinstance(run_id, str) or not run_id.strip() or run_id != latest["run_id"]:
            raise BackupError(
                f"backup run_id {run_id!r} does not match database latest run "
                f"{latest['run_id']!r}"
            )
        if sorted(sources) != sorted(latest["sources"]):
            raise BackupError(
                f"backup sources {sources} do not match database run sources {latest['sources']}"
            )
        expected_snap = latest_snap if latest_snap else actual_snapshot
        if expected_snap is None:
            if snapshot_date is not None:
                raise BackupError(
                    "backup manifest declares snapshot_date but the database has no "
                    "snapshot-date evidence"
                )
        elif snapshot_date != expected_snap:
            raise BackupError(
                f"backup snapshot_date {snapshot_date!r} does not match database evidence "
                f"{expected_snap!r}"
            )
    else:
        # No sync_run evidence: the manifest may not claim a run/source identity,
        # and a non-null snapshot_date must match the DB snapshot table if any.
        if run_id is not None:
            raise BackupError(
                "backup manifest declares run_id but the database has no latest run record"
            )
        if sources:
            raise BackupError(
                "backup manifest declares sources but the database has no latest run record"
            )
        if snapshot_date is not None:
            if actual_snapshot is None or snapshot_date != actual_snapshot:
                raise BackupError(
                    "backup manifest declares snapshot_date but the database has no "
                    f"matching snapshot evidence ({actual_snapshot!r})"
                )

    includes_images = meta.get("includes_images")
    if not isinstance(includes_images, bool):
        raise BackupError("backup manifest includes_images must be a boolean")
    images_dir = backup_dir / IMAGES_SUBDIR
    if includes_images:
        declared_images = meta.get("images_digest")
        if not isinstance(declared_images, dict):
            raise BackupError("backup manifest missing images_digest for included images")
        if images_dir.is_symlink() or not images_dir.is_dir():
            raise BackupError("backup manifest includes images but images/ is missing")
        actual_tree = _tree_digest(images_dir)
        actual_images = {
            "digest": actual_tree["digest"],
            "files": actual_tree["files"],
            "bytes": actual_tree["bytes"],
        }
        if json.dumps(declared_images, sort_keys=True) != json.dumps(actual_images, sort_keys=True):
            raise BackupError("backup images digest does not match images/ contents")
    else:
        if images_dir.exists() or images_dir.is_symlink():
            raise BackupError("backup has unrecorded images/ directory")
        if meta.get("images_digest") is not None:
            raise BackupError("backup manifest has images_digest but includes_images is false")

    return {**meta, "schema_version": schema_version}


def restore_backup(
    backup_dir: Path,
    *,
    db_path: Path,
    state_path: Path | None = None,
    manifest_path: Path | None = None,
    reports_dir: Path | None = None,
    conflicts_path: Path | None = None,
    manual_review_path: Path | None = None,
    dry_run: bool = False,
) -> list[Path]:
    """Restore a validated backup onto the live paths.

    Two-phase: validate + stage in uniquely named temp files, then commit
    under ``sync_lock`` with a durable rollback journal. Failures before commit
    leave live targets untouched; a crash during commit is recovered on the
    next restore/create call by ``recover_interrupted_restore``.
    """
    from pipeline.core.lock import SyncLockError, db_lock_path, sync_lock

    backup_dir = Path(backup_dir)
    db_path = Path(db_path)
    state_path = Path(state_path) if state_path is not None else None
    manifest_path = Path(manifest_path) if manifest_path is not None else None
    reports_dir = Path(reports_dir) if reports_dir is not None else None
    conflicts_path = Path(conflicts_path) if conflicts_path is not None else None
    manual_review_path = Path(manual_review_path) if manual_review_path is not None else None
    # Recover any journal left by an abrupt process termination before staging.
    if not dry_run and _restore_journal_path(db_path).exists():
        try:
            with sync_lock(db_lock_path(db_path)):
                _recover_interrupted_restore_locked(db_path)
        except SyncLockError as exc:
            raise BackupError(f"sync in progress; cannot restore: {exc}") from exc

    implicit_paths = {
        "sync_state": state_path is None,
        "publish_manifest": manifest_path is None,
        "reports": reports_dir is None,
        "conflicts": conflicts_path is None,
        "manual_review": manual_review_path is None,
    }
    state_path = state_path or db_path.parent / ".sync_state.json"
    manifest_path = manifest_path or manifest_path_for(db_path)
    reports_dir = reports_dir or db_path.parent / "reports"
    conflicts_path = conflicts_path or db_path.parent / "data_conflicts.json"
    manual_review_path = manual_review_path or db_path.parent / "manual_review_queue.json"

    # Same-directory datasets share the default runtime filenames. If a custom
    # DB filename is restored while implicit runtime files already exist in that
    # directory, require explicit isolated paths instead of overwriting them.
    shared_runtime = [
        p for p in (state_path, manifest_path, reports_dir,
                    conflicts_path, manual_review_path)
        if p.exists() or p.is_symlink()
    ]
    if db_path.name != "digidex.sqlite" and any(implicit_paths.values()) and shared_runtime:
        raise BackupError(
            "shared runtime files already exist beside this database "
            f"({', '.join(str(p) for p in shared_runtime)}); pass explicit "
            "state_path/manifest_path/reports_dir/conflicts_path/manual_review_path "
            "to isolate this restore"
        )

    info = validate_backup(backup_dir)

    targets = {
        "database": db_path,
        "sync_state": state_path,
        "publish_manifest": manifest_path,
        "report_json": reports_dir / "data-quality.json",
        "report_md": reports_dir / "data-quality.md",
        # optional runtime files when the backup carries them
        "conflicts": conflicts_path,
        "manual_review": manual_review_path,
    }
    staged: list[tuple[Path, Path]] = []
    created_dirs: list[Path] = []

    def _ensure_parent(parent: Path) -> None:
        if parent.exists():
            return
        to_create: list[Path] = []
        p = parent
        while not p.exists():
            to_create.append(p)
            if p.parent == p:
                break
            p = p.parent
        parent.mkdir(parents=True, exist_ok=True)
        for d in reversed(to_create):  # outer -> inner creation order
            if d not in created_dirs:
                created_dirs.append(d)

    try:
        for role, target in targets.items():
            rel = CORE_FILES[role]
            expected_present = role in (info.get("files") or {})
            src = backup_dir / rel
            if not expected_present:
                # recorded missing role: do not touch the live target
                continue
            if src.is_symlink() or not src.is_file():
                raise BackupError(
                    f"backup source for role {role!r} disappeared or is invalid: {src}"
                )
            if dry_run:
                staged.append((src, target))
                continue
            _ensure_parent(target.parent)
            if target.exists() and target.is_dir():
                raise BackupError(f"cannot restore file over existing directory: {target}")
            tmp = _staging_path(target)
            staged.append((tmp, target))  # register before partial copy for cleanup
            try:
                shutil.copy2(src, tmp)
            except OSError as exc:
                raise BackupError(f"staging copy failed for {rel}: {exc}") from exc
        images_src = backup_dir / IMAGES_SUBDIR
        images_target = db_path.parent / IMAGES_SUBDIR
        if info.get("includes_images"):
            if images_src.is_symlink() or not images_src.is_dir():
                raise BackupError(f"backup images directory missing/invalid: {images_src}")
            if dry_run:
                staged.append((images_src, images_target))
            else:
                _ensure_parent(images_target.parent)
                if images_target.exists() and not images_target.is_dir():
                    raise BackupError(
                        f"cannot restore directory over existing file: {images_target}"
                    )
                tmp = _staging_path(images_target)
                staged.append((tmp, images_target))  # register before partial copy
                try:
                    shutil.copytree(images_src, tmp, symlinks=True)
                except OSError as exc:
                    raise BackupError(f"staging images copy failed: {exc}") from exc
        if not dry_run:
            db_entry = next(((tmp, target) for tmp, target in staged if target == db_path), None)
            if db_entry is None or not _temp_db_matches(db_entry[0], info):
                raise BackupError(f"staged database failed re-validation: {db_entry[0] if db_entry else 'missing'}")
            if not _staged_matches_info(staged, info, db_path, targets, images_target):
                raise BackupError("staged restore files do not match validated backup evidence")
    except Exception:
        if not dry_run:
            _cleanup_temps(staged)
            _remove_empty_dirs(created_dirs)
        raise

    if dry_run:
        return [t for _, t in staged]

    journal_db_path = db_path
    try:
        with sync_lock(db_lock_path(db_path)):
            fresh = validate_backup(backup_dir)
            if _evidence_signature(fresh) != _evidence_signature(info):
                raise BackupError(
                    "backup changed between validation and restore commit; refusing"
                )
            if not _staged_matches_info(staged, info, db_path, targets, images_target):
                raise BackupError(
                    "staged restore files changed between staging and commit; refusing"
                )
            committed = _commit_with_rollback(staged, journal_db_path=journal_db_path)
    except SyncLockError as exc:
        _cleanup_temps(staged)
        _remove_empty_dirs(created_dirs)
        raise BackupError(f"sync in progress; cannot restore: {exc}") from exc
    except Exception:
        _cleanup_temps(staged)
        _remove_empty_dirs(created_dirs)
        raise
    return committed


def _staging_path(target: Path) -> Path:
    """Unique hidden staging path beside `target` (same volume for os.replace)."""
    token = secrets.token_hex(6)
    return target.with_name(f".{target.name}.restore-{token}.tmp")


def _remove_path(path: Path) -> None:
    """Remove one of OUR temp/rollback paths (file, symlink or directory)."""
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path)
    except OSError:
        pass


def _is_our_rollback_root(root: Path, parent: Path) -> bool:
    """True only for a rollback dir this process created under `parent`."""
    try:
        return (
            root.name.startswith(_ROLLBACK_PREFIX)
            and root.parent == parent
            and root.is_dir()
            and not root.is_symlink()
        )
    except OSError:
        return False


def _cleanup_rollback_roots(roots: dict[Path, Path]) -> None:
    """Delete verified rollback dirs created by this operation.

    Runs only after a successful commit (or a fully successful rollback).
    Unknown paths or paths outside their creation parent are never touched;
    a cleanup error is reported and the copies are retained.
    """
    for parent, root in roots.items():
        if not _is_our_rollback_root(root, parent):
            logger.error("refusing to clean unverified rollback path %s", root)
            continue
        try:
            shutil.rmtree(root)
        except OSError as exc:
            logger.error(
                "could not clean rollback copy %s (recoverable copies retained): %s",
                root, exc,
            )


def _restore_journal_path(db_path: Path) -> Path:
    key = _hash_bytes(str(Path(db_path).resolve()).casefold().encode("utf-8"))[:12]
    return Path(db_path).parent / f".digidex-restore-{key}.journal.json"


def _write_restore_journal(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2))
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _remove_restore_journal(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.error("could not remove restore journal %s: %s", path, exc)


def _journal_entry_serializable(entry: dict) -> dict:
    return {
        "idx": entry["idx"],
        "target": str(entry["target"]),
        "root": str(entry["root"]),
        "original": str(entry["original"]) if entry.get("original") is not None else None,
        "staged": str(entry["tmp"]),
        "had_original": bool(entry["had_original"]),
        "is_dir": bool(entry["is_dir"]),
        "state": entry["state"],
    }


def _unique_path(root: Path, stem: str, name: str) -> Path:
    p = root / f"{stem}-{name}"
    if p.exists() or p.is_symlink():
        p = root / f"{stem}-{secrets.token_hex(3)}-{name}"
    return p


def _validate_journal_entries(db_path: Path, data: Any) -> list[dict]:
    if not isinstance(data, dict) or data.get("version") != 1:
        raise BackupError("invalid restore journal format")
    if str(Path(db_path).resolve()) != data.get("db_path"):
        raise BackupError("restore journal belongs to a different database path")
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise BackupError("invalid restore journal entries")
    out: list[dict] = []
    for raw in entries:
        if not isinstance(raw, dict):
            raise BackupError("invalid restore journal entry")
        try:
            target = Path(raw["target"])
            root = Path(raw["root"])
            original = Path(raw["original"]) if raw.get("original") is not None else None
            staged = Path(raw["staged"])
        except (KeyError, TypeError) as exc:
            raise BackupError(f"invalid restore journal entry: {exc}") from exc
        if not target.is_absolute() or not root.is_absolute() or not staged.is_absolute():
            raise BackupError("restore journal contains non-absolute paths")
        if root.parent != target.parent or not root.name.startswith(_ROLLBACK_PREFIX):
            raise BackupError(f"restore journal rollback root is not authorized: {root}")
        if _is_link_or_junction(root):
            raise BackupError(f"restore journal rollback root is a link: {root}")
        if original is not None and original.parent != root:
            raise BackupError(f"restore journal original path is not inside rollback root: {original}")
        if staged.parent != target.parent or not staged.name.startswith("."):
            raise BackupError(f"restore journal staged path is not authorized: {staged}")
        out.append({**raw, "target": target, "root": root, "original": original,
                    "staged": staged})
    return out


def _recover_interrupted_restore_locked(db_path: Path) -> bool:
    """Rollback a previous crashed restore commit using its durable journal."""
    db_path = Path(db_path)
    journal_path = _restore_journal_path(db_path)
    if not journal_path.exists():
        return False
    try:
        data = json.loads(journal_path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"unreadable restore journal {journal_path}: {exc}") from exc
    entries = _validate_journal_entries(db_path, data)
    failures: list[str] = []
    roots: dict[Path, Path] = {}
    for entry in reversed(entries):
        target: Path = entry["target"]
        root: Path = entry["root"]
        original: Path | None = entry["original"]
        had_original = bool(entry.get("had_original"))
        staged: Path = entry["staged"]
        try:
            if root.exists():
                if not _is_our_rollback_root(root, target.parent):
                    raise OSError(f"rollback root ownership check failed: {root}")
                roots[target.parent] = root
            if original is not None and (original.exists() or original.is_symlink()):
                if target.exists() or target.is_symlink():
                    root.mkdir(parents=True, exist_ok=True)
                    os.replace(target, _unique_path(root, f"recover-new-{entry.get('idx', 0)}", target.name))
                os.replace(original, target)
            elif had_original:
                state = entry.get("state")
                if state == "prepared" and (target.exists() or target.is_symlink()):
                    # Original move never happened (or target is still original).
                    pass
                else:
                    raise OSError(
                        f"original rollback copy missing for {target} (state={state!r})"
                    )
            else:
                if target.exists() or target.is_symlink():
                    root.mkdir(parents=True, exist_ok=True)
                    os.replace(target, _unique_path(root, f"recover-new-{entry.get('idx', 0)}", target.name))
            if staged.exists() or staged.is_symlink():
                _remove_path(staged)
        except OSError as exc:
            failures.append(f"{target}: {exc}")
    if failures:
        logger.error(
            "interrupted restore recovery FAILED (%s); journal retained at %s",
            "; ".join(failures), journal_path,
        )
        raise BackupError(
            f"interrupted restore recovery incomplete ({'; '.join(failures)}); "
            f"journal and rollback copies retained at {journal_path}"
        )
    _remove_restore_journal(journal_path)
    _cleanup_rollback_roots(roots)
    logger.warning("recovered interrupted restore snapshot for %s", db_path)
    return True


def recover_interrupted_restore(db_path: Path, *, lock: bool = True) -> bool:
    """Public entry: detect and roll back an interrupted restore commit."""
    db_path = Path(db_path)
    if not _restore_journal_path(db_path).exists():
        return False
    if not lock:
        return _recover_interrupted_restore_locked(db_path)
    from .lock import SyncLockError, db_lock_path, sync_lock

    try:
        with sync_lock(db_lock_path(db_path)):
            return _recover_interrupted_restore_locked(db_path)
    except SyncLockError as exc:
        raise BackupError(f"sync in progress; cannot recover restore: {exc}") from exc


def _commit_with_rollback(staged: list[tuple[Path, Path]], *,
                          journal_db_path: Path | None = None) -> list[Path]:
    """Atomically commit staged items with reverse-order rollback.

    P0-2: every rollback entry (with its pre-allocated original path and
    explicit state) is registered BEFORE any os.replace moves an original, and
    a durable journal is written before the first move when ``journal_db_path``
    is supplied, so KeyboardInterrupt/MemoryError or process termination cannot
    lose the original file.
    """
    items: list[tuple[Path, Path, bool]] = []
    for tmp, target in staged:
        if not tmp.exists():
            raise BackupError(f"staged item disappeared before commit: {tmp}")
        is_dir = tmp.is_dir() and not tmp.is_symlink()
        if target.exists() or target.is_symlink():
            target_is_dir = target.is_dir() and not target.is_symlink()
            if target_is_dir != is_dir:
                raise BackupError(
                    f"target type mismatch for {target}: "
                    f"existing={'directory' if target_is_dir else 'file'}, "
                    f"staged={'directory' if is_dir else 'file'}"
                )
        items.append((tmp, target, is_dir))

    roots: dict[Path, Path] = {}

    def _rollback_root(parent: Path) -> Path:
        root = roots.get(parent)
        if root is None:
            root = Path(tempfile.mkdtemp(prefix=_ROLLBACK_PREFIX, dir=str(parent)))
            roots[parent] = root
        return root

    entries: list[dict[str, Any]] = []
    for idx, (tmp, target, is_dir) in enumerate(items):
        had_original = target.exists() or target.is_symlink()
        root = _rollback_root(target.parent)
        original = root / f"orig-{idx}-{target.name}" if had_original else None
        entries.append({
            "idx": idx, "target": target, "root": root, "original": original,
            "tmp": tmp, "is_dir": is_dir, "had_original": had_original,
            "state": "prepared",
        })

    journal_path = _restore_journal_path(journal_db_path) if journal_db_path is not None else None
    journal = None
    if journal_path is not None and journal_db_path is not None:
        journal = {
            "version": 1,
            "db_path": str(Path(journal_db_path).resolve()),
            "entries": [_journal_entry_serializable(e) for e in entries],
        }

    def _flush_journal() -> None:
        if journal_path is not None and journal is not None:
            journal["entries"] = [_journal_entry_serializable(e) for e in entries]
            _write_restore_journal(journal_path, journal)

    try:
        _flush_journal()
        for entry in entries:
            target: Path = entry["target"]
            original: Path | None = entry["original"]
            if entry["had_original"]:
                assert original is not None
                os.replace(target, original)
                entry["state"] = "original_moved"
                _flush_journal()
            os.replace(entry["tmp"], target)
            entry["state"] = "installed"
            _flush_journal()
    except BaseException as exc:
        rollback_failures: list[str] = []
        rolled_count = 0
        for entry in reversed(entries):
            target = entry["target"]
            root = entry["root"]
            original = entry["original"]
            try:
                if entry["had_original"]:
                    if original is not None and (original.exists() or original.is_symlink()):
                        if target.exists() or target.is_symlink():
                            root.mkdir(parents=True, exist_ok=True)
                            os.replace(
                                target,
                                _unique_path(root, f"new-{entry['idx']}", target.name),
                            )
                        os.replace(original, target)
                        entry["state"] = "rolled_back"
                        rolled_count += 1
                    elif entry["state"] == "prepared" and (target.exists() or target.is_symlink()):
                        # No original move happened (or wrapper raised before it).
                        entry["state"] = "unchanged"
                    else:
                        raise OSError(f"original copy missing (expected {original})")
                else:
                    if target.exists() or target.is_symlink():
                        root.mkdir(parents=True, exist_ok=True)
                        os.replace(
                            target,
                            _unique_path(root, f"new-{entry['idx']}", target.name),
                        )
                    entry["state"] = "rolled_back"
                    rolled_count += 1
            except OSError as rexc:
                rollback_failures.append(f"{target}: {rexc}")
        if rollback_failures:
            try:
                _flush_journal()
            except Exception:  # noqa: BLE001
                pass
            retained = ", ".join(str(root) for root in roots.values())
            logger.error(
                "restore rollback FAILED for %d target(s) (%s); original/new copies "
                "retained at %s for manual recovery (journal=%s)",
                len(rollback_failures), "; ".join(rollback_failures), retained, journal_path,
            )
            raise BackupError(
                f"restore failed ({exc!r}) and rollback was incomplete "
                f"({'; '.join(rollback_failures)}); recoverable copies retained at {retained}"
                + (f" (journal {journal_path})" if journal_path else "")
            ) from exc
        logger.warning(
            "restore commit failed (%r); rolled back %d target(s) to the original snapshot",
            exc, rolled_count,
        )
        if journal_path is not None:
            _remove_restore_journal(journal_path)
        _cleanup_rollback_roots(roots)
        raise
    finally:
        for entry in entries:
            tmp = entry["tmp"]
            if tmp.exists():
                _remove_path(tmp)

    if journal_path is not None:
        _remove_restore_journal(journal_path)
    _cleanup_rollback_roots(roots)
    return [entry["target"] for entry in entries]


def _temp_db_matches(tmp: Path, info: dict) -> bool:
    if not verify_integrity(tmp):
        return False
    try:
        if tmp.stat().st_size != info.get("database_size"):
            return False
        if _user_version_strict(tmp) != info.get("schema_version"):
            return False
        if json.dumps(_db_identity(tmp), sort_keys=True, ensure_ascii=False) != \
                json.dumps(info.get("logical_identity"), sort_keys=True, ensure_ascii=False):
            return False
    except (OSError, BackupError):
        return False
    sha = _sha256(tmp)
    return sha is not None and sha == info.get("database_sha256")


def _staged_matches_info(staged: list[tuple[Path, Path]], info: dict,
                         db_path: Path, targets: dict[str, Path] | None = None,
                         images_target: Path | None = None) -> bool:
    """Verify ALL declared-present roles (and images) are staged and match."""
    files_meta = info.get("files") or {}
    by_target = {target: tmp for tmp, target in staged}
    if targets is None:
        targets = {
            "database": db_path,
            "sync_state": db_path.parent / ".sync_state.json",
            "publish_manifest": manifest_path_for(db_path),
            "report_json": db_path.parent / "reports" / "data-quality.json",
            "report_md": db_path.parent / "reports" / "data-quality.md",
            "conflicts": db_path.parent / "data_conflicts.json",
            "manual_review": db_path.parent / "manual_review_queue.json",
        }
    if images_target is None:
        images_target = db_path.parent / IMAGES_SUBDIR
    for role, entry in files_meta.items():
        if role not in targets:
            return False
        tmp = by_target.get(targets[role])
        if tmp is None or tmp.is_symlink() or not tmp.exists():
            return False
        if role == "database":
            if not _temp_db_matches(tmp, info):
                return False
            continue
        if not tmp.is_file():
            return False
        try:
            if tmp.stat().st_size != entry.get("size"):
                return False
            sha = _sha256_required(tmp)
        except (OSError, BackupError):
            return False
        if sha != entry.get("sha256"):
            return False
    if info.get("includes_images"):
        tmp = by_target.get(images_target)
        if tmp is None or tmp.is_symlink() or not tmp.is_dir():
            return False
        try:
            tree = _tree_digest(tmp)
        except BackupError:
            return False
        declared = info.get("images_digest") or {}
        actual = {"digest": tree["digest"], "files": tree["files"], "bytes": tree["bytes"]}
        if json.dumps(declared, sort_keys=True) != json.dumps(actual, sort_keys=True):
            return False
    # No unexpected staged entries beyond declared roles/images.
    expected = {targets[r] for r in files_meta if r in targets}
    if info.get("includes_images"):
        expected.add(images_target)
    if set(by_target) != expected:
        return False
    return True


def _remove_empty_dirs(dirs: list[Path]) -> None:
    """Remove only directories this restore created, and only when empty."""
    for d in sorted(set(dirs), key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass


def _cleanup_temps(staged: list[tuple[Path, Path]]) -> None:
    for tmp, _target in staged:
        if tmp.exists():
            _remove_path(tmp)


def inspect_backup(backup_dir: Path | None = None, *, db_path: Path | None = None) -> dict:
    """Human/script-readable snapshot summary of a backup or the live DB."""
    from .config import DB_PATH, REPORTS_DIR

    if backup_dir is not None:
        info = validate_backup(backup_dir)
        info["path"] = str(backup_dir)
        info["exists"] = True
        info["integrity_ok"] = True  # validate_backup already ran integrity+hash
        info["report_exists"] = (backup_dir / CORE_FILES["report_json"]).exists()
        pm_path = backup_dir / CORE_FILES["publish_manifest"]
        pm = read_manifest(pm_path) if pm_path.exists() else {}
        info["is_incremental_baseline"] = pm.get("is_incremental_baseline")
        info["state_committed"] = pm.get("state_committed")
        info["image_stage"] = pm.get("image_stage") or info.get("image_stage")
        return info
    db = db_path or DB_PATH
    manifest = read_manifest(manifest_path_for(db))
    return {
        "path": str(db),
        "exists": db.exists(),
        "integrity_ok": verify_integrity(db) if db.exists() else False,
        "snapshot_date": (manifest or {}).get("snapshot_date") or _db_snapshot_date(db),
        "run_id": (manifest or {}).get("run_id"),
        "database_sha256": _sha256(db) if db.exists() else None,
        "database_size": db.stat().st_size if db.exists() else 0,
        "schema_version": _read_user_version(db) if db.exists() else 0,
        "image_stage": (manifest or {}).get("image_stage"),
        "is_incremental_baseline": (manifest or {}).get("is_incremental_baseline"),
        "state_committed": (manifest or {}).get("state_committed"),
        "sources": (manifest or {}).get("sources"),
        "report_exists": (REPORTS_DIR / "data-quality.json").exists(),
    }
