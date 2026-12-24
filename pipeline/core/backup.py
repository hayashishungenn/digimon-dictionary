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
from .schema import SCHEMA_VERSION, connect_readonly, verify_integrity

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


def _db_snapshot_date(db_path: Path) -> str | None:
    try:
        conn = connect_readonly(db_path)
        try:
            row = conn.execute(
                "SELECT snapshot_date FROM snapshot ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return row["snapshot_date"] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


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
    if with_images and img_root.exists():
        img_target = out_dir / IMAGES_SUBDIR
        if img_target.exists():
            shutil.rmtree(img_target)
        shutil.copytree(img_root, img_target)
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
    # the backup's schema is the COPY'S actual schema (authoritative); the
    # publish manifest may be stale if the DB was migrated in place after the
    # manifest was written (e.g. v7 manifest, v8 DB).
    db_schema = _read_user_version(db_copy)
    backup_meta = {
        "backup_id": out_dir.name,
        "created_at": _now_ts(),
        "snapshot_date": manifest.get("snapshot_date") or _db_snapshot_date(db_copy),
        "run_id": manifest.get("run_id"),
        "sources": manifest.get("sources"),
        "database_sha256": db_sha,
        "database_size": db_copy.stat().st_size,
        "schema_version": db_schema or manifest.get("schema_version"),
        "includes_images": includes_images,
        "image_stage": manifest.get("image_stage"),
        "files": {
            role: {
                "path": CORE_FILES[role].as_posix(),
                "size": p.stat().st_size,
                "sha256": _sha256(p),
            }
            for role, p in copied.items()
        },
        "missing_files": missing,
    }
    (out_dir / BACKUP_MANIFEST).write_text(
        json.dumps(backup_meta, indent=2, ensure_ascii=False), "utf-8"
    )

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


def prune_backups(backup_root: Path, keep: int, keep_exact: Path | None = None) -> list[Path]:
    """Delete the oldest backups beyond ``keep``; returns removed paths.

    ``keep_exact`` (the backup just created) is never pruned: with ``keep=0``
    only older backups are removed and the new backup is retained.
    """
    kept = list_backups(backup_root)
    if keep_exact is not None and keep_exact not in kept:
        kept = [keep_exact, *kept]
    if keep < 0:
        remove: list[Path] = []
    elif keep == 0 and keep_exact is not None:
        remove = [p for p in kept if p != keep_exact]
    else:
        remove = kept[keep:]
    for p in remove:
        shutil.rmtree(p, ignore_errors=True)
    return remove


def validate_backup(backup_dir: Path) -> dict:
    """Validate a backup directory; raises BackupError on any problem.

    Checks, in order: backup manifest present, every listed core file exists,
    DB SHA-256 matches the manifest, SQLite integrity passes, and the DB schema
    version is not newer than the running code can open (S0-2).
    """
    meta_path = backup_dir / BACKUP_MANIFEST
    if not meta_path.exists():
        raise BackupError(f"not a backup (missing {BACKUP_MANIFEST}): {backup_dir}")
    try:
        meta = json.loads(meta_path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"unreadable backup manifest {meta_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise BackupError(f"invalid backup manifest (not an object): {meta_path}")

    for role, rel in CORE_FILES.items():
        entry = meta.get("files", {}).get(role)
        if entry is None:
            continue  # runtime file was missing at backup time — recorded, not required
        p = backup_dir / rel
        if not p.exists():
            raise BackupError(f"backup is missing {rel} (role={role})")
        # P1-1: every recorded file must match its recorded size + SHA-256, not
        # just the database — a tampered state/report/conflict/review file is
        # detected before any restore could overwrite the live dataset.
        if entry.get("size") is not None and p.stat().st_size != entry["size"]:
            raise BackupError(
                f"{rel} size mismatch: backup.json says {entry['size']}, actual {p.stat().st_size}"
            )
        if entry.get("sha256"):
            actual = _sha256(p)
            if actual != entry["sha256"]:
                raise BackupError(
                    f"{rel} SHA-256 mismatch: backup.json says {entry['sha256']}, actual {actual}"
                )

    db_copy = backup_dir / CORE_FILES["database"]
    if not db_copy.exists():
        raise BackupError(f"backup is missing database: {db_copy}")

    db_sha = _sha256(db_copy)
    if meta.get("database_sha256") and db_sha != meta["database_sha256"]:
        raise BackupError(
            f"database SHA-256 mismatch: backup.json says {meta['database_sha256']}, "
            f"actual {db_sha}"
        )
    if not verify_integrity(db_copy):
        raise BackupError(f"backup database failed SQLite integrity_check: {db_copy}")
    try:
        _conn = connect_readonly(db_copy, immutable=True)
        try:
            if _conn.execute("PRAGMA foreign_key_check").fetchall():
                raise BackupError(f"backup database failed foreign_key_check: {db_copy}")
            _tables = {r[0] for r in _conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()}
            if "digimon" not in _tables:
                raise BackupError(f"backup database has no digimon table: {db_copy}")
        finally:
            _conn.close()
    except sqlite3.Error as exc:
        raise BackupError(f"backup database is unreadable: {db_copy}: {exc}") from exc

    schema_version = meta.get("schema_version") or _read_user_version(db_copy)
    if schema_version and int(schema_version) > SCHEMA_VERSION:
        raise BackupError(
            f"backup schema_version {schema_version} is newer than this build "
            f"({SCHEMA_VERSION}); refusing to restore"
        )
    return {**meta, "schema_version": int(schema_version or 0)}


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
        # the staged DB temp must be a valid, matching database
        if not dry_run:
            db_entry = next(((tmp, target) for tmp, target in staged if target == db_path), None)
            if db_entry is not None and not _temp_db_matches(db_entry[0], info):
                raise BackupError(f"staged database failed re-validation: {db_entry[0]}")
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
    sha = _sha256(tmp)
    return sha == info.get("database_sha256")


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
