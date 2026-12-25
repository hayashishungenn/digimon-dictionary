"""migrate-image-paths: rewrite image paths to the cache-root-relative contract.

P0-1: ``digimon_image.local_path`` and ``digimon.thumbnail`` must hold ONLY
cache-root-relative paths (e.g. ``digi_00001_ab12cd34.png``,
``thumbs/digi_00001.png``) or NULL — never absolute checkout paths.

This migration:
- verifies DB integrity first and creates a full backup (DB + image cache)
  before touching anything (there is NO --no-backup escape hatch);
- relocates legacy ``<...>/data/images/<file>`` absolute paths BY FILENAME
  against the resolved cache root, renaming main files to the canonical
  hash-based name ``digi_<id>_<sha8>.<ext>``;
- never marks a non-existent file downloaded and never touches ``remote_url``;
- backfills thumbnail metadata from the existing ``thumbs/digi_<id>.png``
  cache (no network, no re-derivation) and ``digimon.thumbnail``;
- is idempotent (a second run is a no-op).

Usage:
    uv run python scripts/migrate_image_paths.py [--db PATH] [--dry-run]
console script: migrate-image-paths
"""
from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
from pathlib import Path

from pipeline.core.backup import create_backup
from pipeline.core.config import DB_PATH
from pipeline.core.images import (
    image_cache_root,
    is_bad_stored_path,
    is_within,
    main_rel,
    rebase_legacy,
    thumbs_dir,
)
from pipeline.core.lock import db_lock_path, sync_lock
from pipeline.core.manifest import stamp_db_hash
from pipeline.core.schema import (
    SCHEMA_VERSION,
    checkpoint_and_close,
    connect,
    connect_readonly,
    create_schema,
    verify_integrity,
    verify_publishable_database,
)

logger = logging.getLogger("migrate-image-paths")

FAIL_MISSING = "local file missing after path migration"
FAIL_UNLOCATABLE = "unlocatable path"


def _restamp_hashes(db_path: Path) -> None:
    """Refresh manifest + report hashes after the migration changed the DB
    bytes (shared with the image stage via manifest.stamp_db_hash). Best
    effort — a failure only warns so a successful migration is not aborted."""
    try:
        stamp_db_hash(db_path)
    except (OSError, ValueError) as exc:
        logger.warning("could not refresh manifest/report hashes after migration: %s", exc)


def _canonical_name(digimon_id: int, remote_url: str | None, current_rel: str) -> str:
    """The on-disk canonical (hash-based) cache-root-relative name for a main
    image, fallbacking to the current relative name when no URL is available."""
    return main_rel(digimon_id, remote_url or current_rel)


def was_absolute(stored: str) -> bool:
    """True when the stored value itself violates the relative contract."""
    return bool(is_bad_stored_path(stored))


def _print_report(db_path: Path, stats: dict, remaining_bad: int, created_backup: Path | None,
                  dry_run: bool) -> None:
    print("\nmigrate-image-paths report")
    print(f"  digimon_image rows touched        : {stats['touched']}")
    print(f"  migrated (abs -> relative)        : {stats['migrated']}")
    print(f"  renamed to hash filename          : {stats['renamed_files']}")
    print(f"  already-relative, file present    : {stats['already_relative_ok']}")
    print(f"  missing file  -> failed           : {stats['missing']}")
    print(f"  missing relative file -> failed   : {stats['missing_relative']}")
    print(f"  unlocatable    -> failed          : {stats['unlocatable']}")
    if not dry_run:
        print(f"  thumbnail rows created/updated    : {stats.get('thumbnails_created', 0)}")
        print(f"  thumbnail failures               : {stats.get('thumbnail_failures', 0)}")
        print(f"  main-image metadata enriched     : {stats.get('metadata_enriched', 0)}")
    print(f"  forbidden paths remaining         : {remaining_bad}")
    if created_backup is not None:
        print(f"  backed up at                      : {created_backup}")


def _migrate_rows(conn: sqlite3.Connection, cache_root: Path, stats: dict, *, dry_run: bool,
                  renames: list[tuple[Path, Path]] | None = None) -> None:
    """Rewrite local_path values on `conn` (caller controls the transaction)."""
    renamed_map: dict[str, str] = {}
    rows = conn.execute(
        """SELECT id, digimon_id, image_type, remote_url, local_path, download_status
           FROM digimon_image ORDER BY id"""
    ).fetchall()
    for row in rows:
        row_id, digimon_id, image_type = row["id"], row["digimon_id"], row["image_type"]
        remote_url, stored = row["remote_url"], row["local_path"]
        if not stored:
            continue  # already NULL — untouched

        rel = rebase_legacy(stored)
        if rel is None or is_bad_stored_path(rel):
            stats["unlocatable"] += 1
            if not dry_run:
                conn.execute(
                    "UPDATE digimon_image SET local_path=NULL, download_status='failed', "
                    "failure_reason=? WHERE id=?",
                    [FAIL_UNLOCATABLE, row_id],
                )
            continue

        candidate = cache_root / rel
        if not is_within(cache_root, candidate):
            stats["unlocatable"] += 1
            if not dry_run:
                conn.execute(
                    "UPDATE digimon_image SET local_path=NULL, download_status='failed', "
                    "failure_reason=? WHERE id=?",
                    [FAIL_UNLOCATABLE, row_id],
                )
            continue

        planned_new = renamed_map.get(rel)
        if planned_new is not None:
            # An earlier row pointing at the same legacy file already renamed
            # it: reuse that mapping instead of reporting this row missing.
            file_exists = True
        else:
            file_exists = candidate.is_file()
        abs_was = was_absolute(stored)
        if image_type == "main_image":
            if file_exists:
                if planned_new is not None:
                    new_rel = planned_new
                else:
                    new_rel = _canonical_name(digimon_id, remote_url, rel)
                    if new_rel != rel and (cache_root / new_rel).exists():
                        new_rel = rel  # collision — keep the existing file name
                    if new_rel != rel:
                        renamed_map[rel] = new_rel
                        stats["renamed_files"] += 1
                        if not dry_run:
                            new_abs = cache_root / new_rel
                            os.replace(candidate, new_abs)
                            if renames is not None:
                                renames.append((candidate, new_abs))
                if abs_was:
                    stats["migrated"] += 1
                else:
                    stats["already_relative_ok"] += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=?, download_status='downloaded', "
                        "failure_reason=NULL WHERE id=?",
                        [new_rel, row_id],
                    )
            else:
                if abs_was:
                    stats["missing"] += 1
                else:
                    stats["missing_relative"] += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=NULL, download_status='failed', "
                        "failure_reason=? WHERE id=?",
                        [FAIL_MISSING, row_id],
                    )
        else:
            # thumbnail rows: normalize to relative; never 'downloaded' when the
            # local file is gone.
            new_rel = to_posix(rel)
            if file_exists:
                if abs_was:
                    stats["migrated"] += 1
                else:
                    stats["already_relative_ok"] += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=?, download_status='downloaded', "
                        "failure_reason=NULL WHERE id=?",
                        [new_rel, row_id],
                    )
            else:
                stats["missing_relative" if not abs_was else "missing"] += 1
                if not dry_run:
                    conn.execute(
                        "UPDATE digimon_image SET local_path=NULL, download_status='failed', "
                        "failure_reason=? WHERE id=?",
                        [FAIL_MISSING, row_id],
                    )
        stats["touched"] += 1


def _reverse_renames(renames: list[tuple[Path, Path]]) -> None:
    for old_abs, new_abs in reversed(renames):
        try:
            if new_abs.exists() and not old_abs.exists():
                os.replace(new_abs, old_abs)
        except OSError as exc:
            logger.error("could not reverse image rename %s -> %s: %s", new_abs, old_abs, exc)


def _run_dry(db_path: Path) -> int:
    """Strictly read-only dry-run: no schema change, checkpoint, backup, lock
    file or SQLite sidecar (-wal/-shm/-journal) is created or modified."""
    if not db_path.is_file():
        print(f"ERROR: database not found: {db_path}", file=sys.stderr)
        return 1
    journal = Path(str(db_path) + "-journal")
    wal = Path(str(db_path) + "-wal")
    if journal.exists() or (wal.exists() and wal.stat().st_size > 0):
        print(
            "ERROR: database has an uncheckpointed WAL/journal; a side-effect-free "
            "dry-run cannot read it consistently. Checkpoint/close writers first.",
            file=sys.stderr,
        )
        return 1
    if not verify_integrity(db_path):
        print("ERROR: database is missing/empty/corrupt; refusing dry-run", file=sys.stderr)
        return 1
    cache_root = image_cache_root(db_path)
    stats = {"migrated": 0, "renamed_files": 0, "already_relative_ok": 0,
             "missing_relative": 0, "missing": 0, "unlocatable": 0, "touched": 0}
    try:
        conn = connect_readonly(db_path, immutable=True)
        try:
            _migrate_rows(conn, cache_root, stats, dry_run=True)
            remaining_bad = _count_bad_paths_conn(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"ERROR: database unreadable for dry-run: {exc}", file=sys.stderr)
        return 1
    _print_report(db_path, stats, remaining_bad, None, dry_run=True)
    print("\nDRY RUN — no files or database changed; backup skipped.")
    return 0


def _run(db_path: Path, *, dry_run: bool = False, backup_dir: Path | None = None) -> int:
    if dry_run:
        return _run_dry(db_path)
    if not db_path.exists():
        print(f"ERROR: database not found: {db_path}", file=sys.stderr)
        return 1
    from pipeline.core.lock import SyncLockError

    try:
        with sync_lock(db_lock_path(db_path)):
            return _run_locked_migration(db_path, backup_dir=backup_dir)
    except SyncLockError as exc:
        print(f"ERROR: another sync/restore holds the database lock: {exc}", file=sys.stderr)
        return 1


def _run_locked_migration(db_path: Path, *, backup_dir: Path | None = None) -> int:
    """All identity checks, backup, changes, commit and acceptance under one lock."""
    if not verify_integrity(db_path):
        print("ERROR: database missing/empty/corrupt or has unhandled WAL/journal; "
              "refusing to migrate", file=sys.stderr)
        return 1
    # Schema migration (if needed) runs inside this lock and is itself backed up
    # by create_schema's verified pre-migration snapshot.
    try:
        conn = connect(db_path)
        try:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if ver != SCHEMA_VERSION:
                create_schema(conn)  # verified backup + atomic migration
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: schema verification/migration failed — not migrating: {exc}", file=sys.stderr)
        return 1
    if not verify_publishable_database(db_path, require_business_rows=False):
        print("ERROR: database failed publishable schema/integrity checks; refusing to migrate",
              file=sys.stderr)
        return 1

    cache_root = image_cache_root(db_path)
    created_backup: Path | None = None
    # --backup-dir is a root directory; each migration creates its own unique
    # backup subdirectory (never overwrite an existing backup target).
    backup_out: Path | None = None
    if backup_dir is not None:
        import secrets
        from datetime import UTC, datetime

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        backup_out = backup_dir / f"backup-{stamp}-{secrets.token_hex(2)}"
    try:
        created_backup = create_backup(db_path=db_path, with_images=True,
                                       images_dir=cache_root, out_dir=backup_out, lock=False)
        print(f"backed up to: {created_backup}")
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: backup failed — not migrating: {exc}", file=sys.stderr)
        return 1

    stats = {"migrated": 0, "renamed_files": 0, "already_relative_ok": 0,
             "missing_relative": 0, "missing": 0, "unlocatable": 0, "touched": 0,
             "thumbnails_created": 0, "thumbnail_failures": 0, "metadata_enriched": 0}
    renames: list[tuple[Path, Path]] = []
    thumbs_root = thumbs_dir(cache_root)
    before_thumbs = {p.name for p in thumbs_root.glob("*")} if thumbs_root.exists() else set()

    conn = connect(db_path)
    try:
        _migrate_rows(conn, cache_root, stats, dry_run=False, renames=renames)
        # Thumbnail/metadata rows are written in the SAME transaction (no
        # intermediate commit), so a failure rolls the whole DB change back.
        from scripts.download_images import backfill_metadata, ensure_thumbnails

        derived, thumb_failed = ensure_thumbnails(conn, cache_root=cache_root, commit=False)
        enriched = backfill_metadata(conn, cache_root=cache_root, commit=False)
        stats["thumbnails_created"] = derived
        stats["thumbnail_failures"] = thumb_failed
        stats["metadata_enriched"] = enriched
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _reverse_renames(renames)
        # remove thumbnail files this failed run created (never pre-existing ones)
        if thumbs_root.exists():
            for p in thumbs_root.glob("*"):
                if p.name not in before_thumbs:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        print(f"ERROR: migration write phase failed; database and file renames rolled "
              f"back: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass

    if not checkpoint_and_close(connect(db_path)):
        print("ERROR: final WAL checkpoint failed; hashes not refreshed", file=sys.stderr)
        return 1
    remaining_bad = _count_bad_paths(db_path)
    failed_rows = _count_failed_rows(db_path)
    _print_report(db_path, stats, remaining_bad, created_backup, dry_run=False)

    if failed_rows:
        print(f"\nWARNING: {failed_rows} rows marked failed — "
              "re-run scripts/download_images.py to retry.")
    if remaining_bad:
        print(f"\nERROR: {remaining_bad} forbidden (absolute/..) paths remain.", file=sys.stderr)
        return 1
    _restamp_hashes(db_path)
    print("\nmigration complete.")
    return 0


def to_posix(rel: str) -> str:
    return rel.replace("\\", "/")


def _count_bad_paths_conn(con: sqlite3.Connection) -> int:
    bad = 0
    for (p,) in con.execute(
        "SELECT local_path FROM digimon_image WHERE local_path IS NOT NULL"
    ).fetchall():
        if is_bad_stored_path(p):
            bad += 1
    for (t,) in con.execute(
        "SELECT thumbnail FROM digimon WHERE thumbnail IS NOT NULL AND TRIM(thumbnail) != ''"
    ).fetchall():
        if is_bad_stored_path(t):
            bad += 1
    return bad


def _count_bad_paths(db_path: Path) -> int:
    con = connect_readonly(db_path, immutable=True)
    try:
        return _count_bad_paths_conn(con)
    finally:
        con.close()


def _count_failed_rows(db_path: Path) -> int:
    con = connect_readonly(db_path, immutable=True)
    try:
        return con.execute(
            "SELECT COUNT(*) FROM digimon_image WHERE download_status='failed'"
        ).fetchone()[0]
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rewrite image paths to the relative contract (P0-1)")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--backup-dir", type=Path, default=None,
                    help="backup location (default: data/backups/backup-<ts>)")
    ap.add_argument("--dry-run", action="store_true", help="report only; no backup, no writes")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    db_path = args.db or Path(os.environ.get("DIGIDEX_DB", str(DB_PATH)))
    return _run(db_path, dry_run=args.dry_run, backup_dir=args.backup_dir)


if __name__ == "__main__":
    raise SystemExit(main())