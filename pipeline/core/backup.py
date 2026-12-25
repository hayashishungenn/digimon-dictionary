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
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S")


def _sha256(path: Path) -> str | None:
    try:
        return _hash_bytes(path.read_bytes())
    except OSError:
        return None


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
            if p.is_symlink():
                raise BackupError(f"symlink not allowed in backup tree: {p}")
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
    if not db_path.exists():
        raise BackupError(f"database does not exist: {db_path}")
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
    """Create a timestamped backup directory and return its path.

    The copied database is validated (integrity + hash) before ``backup.json``
    is written, so a corrupted copy never masquerades as a valid backup.
    ``keep`` prunes the oldest backups beyond the newest ``keep`` — always
    inside the backup ROOT that holds ``out_dir`` (a custom ``--out`` never
    prunes the default root, P1-1).

    ``conflicts_path`` / ``manual_review_path`` default to
    ``CONFLICT_PATH`` / ``MANUAL_REVIEW_PATH``; a missing optional file is
    recorded in ``missing_files`` (not a backup failure). Every copied file is
    recorded in ``backup.json`` with its relative path, size and SHA-256 so a
    later ``validate_backup`` can detect tampering.
    """
    from .config import REPORTS_DIR

    reports_dir = reports_dir or REPORTS_DIR
    manifest_path = manifest_path or manifest_path_for(db_path)
    conflicts_path = conflicts_path or CONFLICT_PATH
    manual_review_path = manual_review_path or MANUAL_REVIEW_PATH
    out_dir = out_dir or BACKUP_DIR / f"backup-{_now_ts()}"
    backup_root = out_dir.parent

    if not db_path.exists():
        raise BackupError(f"database does not exist: {db_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "reports").mkdir(parents=True, exist_ok=True)

    # copy core files that exist (a missing runtime file is not a backup failure
    # for the database itself, but the backup manifest must record it).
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
        target = out_dir / CORE_FILES[role]
        if not src.exists():
            missing.append(role)
            continue
        if role == "database":
            # Consistent online snapshot via SQLite's backup API: includes
            # committed WAL frames and never depends on a raw file copy of an
            # uncheckpointed WAL (Helium P0-2/P0-4).
            _consistent_db_copy(src, target)
        else:
            shutil.copy2(src, target)
        copied[role] = target

    img_root = images_dir or IMAGES_DIR
    images_digest = None
    if with_images and img_root.exists():
        img_target = out_dir / IMAGES_SUBDIR
        if img_target.exists():
            shutil.rmtree(img_target)
        shutil.copytree(img_root, img_target)
        tree = _tree_digest(img_target)
        images_digest = {
            "digest": tree["digest"], "files": tree["files"], "bytes": tree["bytes"],
        }
        includes_images = True
    else:
        includes_images = False

    db_copy = out_dir / CORE_FILES["database"]
    if "database" not in copied or not verify_integrity(db_copy) \
            or not _validate_db_backup(db_copy, source_db=db_path):
        # leave no half-built backup dir behind
        shutil.rmtree(out_dir, ignore_errors=True)
        raise BackupError(f"backed-up database failed validation: {db_copy}")

    manifest = read_manifest(manifest_path) or {}
    db_sha = _sha256(db_copy)
    db_size = db_copy.stat().st_size
    # the backup's schema/identity/snapshot are the COPY'S actual values
    # (authoritative); a stale publish manifest never overrides the DB.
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
        "files": {
            role: {
                "path": CORE_FILES[role].as_posix(),
                "size": p.stat().st_size,
                "sha256": _sha256(p),
            }
            for role, p in copied.items()
        },
        "missing_files": sorted(missing),
    }
    (out_dir / BACKUP_MANIFEST).write_text(
        json.dumps(backup_meta, indent=2, ensure_ascii=False), "utf-8"
    )
    # self-check: never hand back a backup that its own strict validator rejects
    try:
        validate_backup(out_dir)
    except BackupError:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise

    if keep is not None:
        pruned = prune_backups(backup_root, keep=keep, keep_exact=out_dir)
        if pruned:
            print(f"pruned old backups: {[p.name for p in pruned]}")
    return out_dir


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

    ``keep_exact`` (the backup just created) is always retained regardless of
    its sort position or ``keep`` value. Removal follows the real newest-first
    order of backups under ``backup_root``; deletion failures are logged and
    never counted as removed.
    """
    if keep < 0:
        return []
    ordered = list_backups(backup_root)
    if keep_exact is not None:
        keep_exact = Path(keep_exact)
        if keep_exact not in ordered and keep_exact.exists():
            ordered = [keep_exact, *ordered]
    victims: list[Path] = []
    if keep_exact is not None:
        # Always leave keep_exact; when keep>0 also leave the newest keep-1 others.
        target = max(keep, 1)
        remaining = list(ordered)
        while len(remaining) > target:
            victim = next((p for p in reversed(remaining) if p != keep_exact), None)
            if victim is None:
                break
            remaining.remove(victim)
            victims.append(victim)
    else:
        victims = ordered[keep:]
    removed: list[Path] = []
    root = Path(backup_root)
    for p in victims:
        try:
            if p.parent != root or p == keep_exact or not p.is_dir() or p.is_symlink():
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
    if snapshot_date is None:
        # Null is only valid when neither the DB snapshot table nor its latest
        # sync_run carries snapshot-date evidence.
        if actual_snapshot is not None or latest_snap:
            raise BackupError("backup manifest missing snapshot_date for a database with snapshots")
    else:
        if actual_snapshot is not None and actual_snapshot != snapshot_date:
            # The snapshot table's latest row is authoritative unless the DB's
            # latest sync_run carries a source snapshot date (both are DB-owned;
            # when they disagree the run date below still binds the manifest).
            if not latest_snap:
                raise BackupError(
                    f"backup snapshot_date {snapshot_date!r} does not match database snapshot "
                    f"{actual_snapshot!r}"
                )
    sources = meta.get("sources")
    if not isinstance(sources, list) or not all(
        isinstance(x, str) and x.strip() for x in sources
    ):
        raise BackupError("backup manifest missing valid sources list")
    run_id = meta.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise BackupError("backup manifest run_id must be a non-empty string or null")
    if latest is not None:
        if run_id is not None and run_id != latest["run_id"]:
            raise BackupError(
                f"backup run_id {run_id!r} does not match database latest run "
                f"{latest['run_id']!r}"
            )
        if latest["sources"] and sorted(sources) != sorted(latest["sources"]):
            raise BackupError(
                f"backup sources {sources} do not match database run sources {latest['sources']}"
            )
        if latest_snap and latest_snap != snapshot_date:
            raise BackupError(
                f"backup snapshot_date {snapshot_date!r} does not match database run "
                f"{latest_snap!r}"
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
    dry_run: bool = False,
) -> list[Path]:
    """Restore a validated backup onto the live paths.

    Two-phase: first validate the backup and stage every target as a ``.tmp``
    file (DB temp re-verified), then atomically replace each target. A failure
    in the staging phase leaves the live DB untouched. Returns the restored
    paths (for dry_run, the paths that *would* be restored).

    Runtime records (sync state / manifest / reports) default to the TARGET's
    directory — never the global data/ dir — so restoring to a non-default
    path cannot clobber the live dataset's runtime files (review finding).
    """
    from .config import REPORTS_DIR  # noqa: F401  (used only via default)

    # defaults follow the target's directory, not the global data/ paths
    state_path = state_path or db_path.parent / ".sync_state.json"
    manifest_path = manifest_path or manifest_path_for(db_path)
    reports_dir = reports_dir or db_path.parent / "reports"
    info = validate_backup(backup_dir)

    targets = {
        "database": db_path,
        "sync_state": state_path,
        "publish_manifest": manifest_path,
        "report_json": reports_dir / "data-quality.json",
        "report_md": reports_dir / "data-quality.md",
        # P1-1: conflicts / manual review ride along when the backup has them
        # (optional — a backup made before these files existed is still valid).
        "conflicts": db_path.parent / "data_conflicts.json",
        "manual_review": db_path.parent / "manual_review_queue.json",
    }
    staged: list[tuple[Path, Path]] = []  # (temp/source, target)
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
            src = backup_dir / rel
            if not src.exists():
                continue  # runtime file was not in this backup
            if dry_run:
                staged.append((src, target))  # nothing written, no dirs created
                continue
            _ensure_parent(target.parent)
            if target.exists() and target.is_dir():
                raise BackupError(f"cannot restore file over existing directory: {target}")
            tmp = _staging_path(target)
            shutil.copy2(src, tmp)
            staged.append((tmp, target))
        # P2-06: a backup made with --with-images carries an images/ dir — restore
        # it beside the target DB so the image cache comes back with the data.
        images_src = backup_dir / IMAGES_SUBDIR
        images_target = db_path.parent / IMAGES_SUBDIR
        if images_src.is_dir():
            if dry_run:
                staged.append((images_src, images_target))
            else:
                _ensure_parent(images_target.parent)
                if images_target.exists() and not images_target.is_dir():
                    raise BackupError(
                        f"cannot restore directory over existing file: {images_target}"
                    )
                tmp = _staging_path(images_target)
                shutil.copytree(images_src, tmp)
                staged.append((tmp, images_target))
        # every staged item is bound back to the validated manifest evidence
        if not dry_run:
            db_entry = next(((tmp, target) for tmp, target in staged if target == db_path), None)
            if db_entry is not None and not _temp_db_matches(db_entry[0], info):
                raise BackupError(f"staged database failed re-validation: {db_entry[0]}")
            if not _staged_matches_info(staged, info, db_path):
                raise BackupError("staged restore files do not match validated backup evidence")
    except Exception:
        if not dry_run:
            _cleanup_temps(staged)
            _remove_empty_dirs(created_dirs)
        raise

    if dry_run:
        return [t for _, t in staged]

    # commit phase — serialized with the sync pipeline and made rollback-safe
    # (P1-05): every live target is first moved into a private rollback dir,
    # then the staged file/directory is atomically moved in. If ANY replace
    # fails, every already-committed target is restored in reverse order, so
    # all live files stay from a single snapshot (DB + state + manifest + reports).
    from pipeline.core.lock import SyncLockError, db_lock_path, sync_lock

    try:
        with sync_lock(db_lock_path(db_path)):
            # TOCTOU re-check: the backup directory and every staged copy must
            # still be the exact evidence validated above, re-validated while
            # holding the same writer lock used for the commit.
            fresh = validate_backup(backup_dir)
            if _evidence_signature(fresh) != _evidence_signature(info):
                raise BackupError(
                    "backup changed between validation and restore commit; refusing"
                )
            if not _staged_matches_info(staged, info, db_path):
                raise BackupError(
                    "staged restore files changed between staging and commit; refusing"
                )
            committed = _commit_with_rollback(staged)
    except SyncLockError as exc:
        _cleanup_temps(staged)
        _remove_empty_dirs(created_dirs)
        raise BackupError(f"sync in progress; cannot restore: {exc}") from exc
    except Exception:
        # Preflight/type-mismatch failures happen before _commit_with_rollback
        # enters its own cleanup; remove only our uniquely-named staging temps
        # and any target directories we created that are still empty.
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


def _commit_with_rollback(staged: list[tuple[Path, Path]]) -> list[Path]:
    """Atomically commit staged items with reverse-order rollback.

    Files and directories are handled with explicit kinds. Originals are moved
    into a per-parent ``.digidex-rollback-*`` directory created by this call
    (never a fixed sibling name like ``images.rollback``). The staged item is
    then moved into place with ``os.replace``. On any failure the placed items
    are moved aside and their originals restored in reverse order. Rollback
    copies are deleted only after a successful commit and only when verified
    to be our dedicated rollback dirs; if rollback itself fails the copies are
    retained and the error reports their location.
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

    placed: list[dict[str, Any]] = []
    try:
        for idx, (tmp, target, is_dir) in enumerate(items):
            original: Path | None = None
            if target.exists() or target.is_symlink():
                root = _rollback_root(target.parent)
                original = root / f"orig-{idx}-{target.name}"
                os.replace(target, original)  # move the original aside
            entry = {
                "idx": idx, "target": target, "original": original,
                "is_dir": is_dir, "committed": False,
            }
            placed.append(entry)
            os.replace(tmp, target)  # atomic replace (file or directory)
            entry["committed"] = True
    except BaseException as exc:
        rollback_failures: list[str] = []
        # Roll back every placed target in REVERSE order. The new content is
        # moved aside into the rollback dir (works uniformly for files and
        # non-empty dirs on Windows/POSIX), then the original is moved back.
        for entry in reversed(placed):
            target: Path = entry["target"]
            original: Path | None = entry["original"]
            idx: int = entry["idx"]
            try:
                root = _rollback_root(target.parent)
                if target.exists() or target.is_symlink():
                    os.replace(target, root / f"new-{idx}-{target.name}")
                if original is not None:
                    if original.exists() or original.is_symlink():
                        os.replace(original, target)
                    else:
                        raise OSError(f"original copy missing (expected {original})")
                # original is None -> target was newly created by this commit;
                # it is now moved aside into our rollback dir, restoring absence.
            except OSError as rexc:
                rollback_failures.append(f"{target}: {rexc}")
        if rollback_failures:
            retained = ", ".join(str(root) for root in roots.values())
            logger.error(
                "restore rollback FAILED for %d target(s) (%s); original/new copies "
                "retained at %s for manual recovery",
                len(rollback_failures), "; ".join(rollback_failures), retained,
            )
            raise BackupError(
                f"restore failed ({exc!r}) and rollback was incomplete "
                f"({'; '.join(rollback_failures)}); recoverable copies retained at {retained}"
            ) from exc
        logger.warning(
            "restore commit failed (%r); rolled back %d target(s) to the original snapshot",
            exc, len(placed),
        )
        _cleanup_rollback_roots(roots)
        raise
    finally:
        # remove staged temps that were never moved into place (on success they
        # were os.replace'd to their targets and no longer exist)
        for tmp, _target, _is_dir in items:
            if tmp.exists():
                _remove_path(tmp)

    # success: drop only the rollback copies created by this operation
    _cleanup_rollback_roots(roots)
    return [target for _, target, _ in items]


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
                         db_path: Path) -> bool:
    """Verify every staged file/dir still matches the validated manifest."""
    files_meta = info.get("files") or {}
    for tmp, target in staged:
        if target == db_path:
            if not _temp_db_matches(tmp, info):
                return False
            continue
        # map back from target name relative to db parent for runtime roles,
        # and identify images dir separately
        if tmp.is_dir() and not tmp.is_symlink():
            if target.name == IMAGES_SUBDIR:
                if not info.get("includes_images"):
                    return False
                try:
                    tree = _tree_digest(tmp)
                except BackupError:
                    return False
                declared = info.get("images_digest") or {}
                actual = {"digest": tree["digest"], "files": tree["files"], "bytes": tree["bytes"]}
                if json.dumps(declared, sort_keys=True) != json.dumps(actual, sort_keys=True):
                    return False
                continue
            return False
        role = None
        for r, rel in CORE_FILES.items():
            if r == "database":
                continue
            if target.name == rel.name:
                role = r
                break
        if role is None or role not in files_meta:
            return False
        entry = files_meta[role]
        try:
            if tmp.is_symlink() or not tmp.is_file():
                return False
            if tmp.stat().st_size != entry.get("size"):
                return False
            sha = _sha256(tmp)
        except OSError:
            return False
        if sha is None or sha != entry.get("sha256"):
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
