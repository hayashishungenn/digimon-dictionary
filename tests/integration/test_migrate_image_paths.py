"""P0-1 tests: scripts/migrate_image_paths.py.

The migration rewrites legacy absolute ``local_path`` values to the
cache-root-relative contract (hashing filenames), never marks a missing file
downloaded, preserves ``remote_url``, auto-backs-up first, backfills thumbnail
metadata, and is idempotent.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import scripts.migrate_image_paths as migrate
from pipeline.core.images import is_bad_stored_path, main_rel
from pipeline.core.schema import connect, create_schema

LEGACY_ROOT = r"C:\Users\old\Github\Digimon_Dictionary\data\images"


def _real_png(w: int = 200, h: int = 150) -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGBA", (w, h), (255, 0, 0, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _sqlite(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _make_db(path: Path, cache_root: Path, main_rows: list[dict],
             main_files: dict[str, bytes] | None = None,
             thumb_files: dict[str, bytes] | None = None) -> None:
    """Build a schema-v8 DB with digimon + digimon_image rows and cache files."""
    assert main_rows, "need at least one row"
    conn = _sqlite(path)
    create_schema(conn)
    for row in main_rows:
        did = row["digimon_id"]
        conn.execute("INSERT OR IGNORE INTO digimon(id, canonical_slug) VALUES(?, ?)",
                     [did, f"d{did}"])
        conn.execute(
            """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path, download_status)
               VALUES(?, 'main_image', ?, ?, ?)""",
            [did, row.get("remote_url"), row.get("local_path"), row.get("download_status", "downloaded")],
        )
    conn.commit()
    conn.close()

    for name, data in (main_files or {}).items():
        (cache_root / name).parent.mkdir(parents=True, exist_ok=True)
        (cache_root / name).write_bytes(data)
    for name, data in (thumb_files or {}).items():
        (cache_root / name).parent.mkdir(parents=True, exist_ok=True)
        (cache_root / name).write_bytes(data)


def _image_rows(path: Path):
    conn = connect(path)
    try:
        return conn.execute(
            """SELECT id, digimon_id, image_type, remote_url, local_path, download_status, failure_reason
               FROM digimon_image ORDER BY id"""
        ).fetchall()
    finally:
        conn.close()


def _thumb_row(path: Path, digimon_id: int):
    conn = connect(path)
    try:
        return conn.execute(
            "SELECT * FROM digimon_image WHERE digimon_id=? AND image_type='thumbnail'",
            [digimon_id],
        ).fetchone()
    finally:
        conn.close()


def _digimon_thumbnail(path: Path, digimon_id: int):
    conn = connect(path)
    try:
        return conn.execute("SELECT thumbnail FROM digimon WHERE id=?", [digimon_id]).fetchone()[0]
    finally:
        conn.close()


def _forbidden_count(path: Path) -> int:
    bad = 0
    for r in _image_rows(path):
        if r["local_path"] and is_bad_stored_path(r["local_path"]):
            bad += 1
    conn = connect(path)
    try:
        for (t,) in conn.execute(
            "SELECT thumbnail FROM digimon WHERE thumbnail IS NOT NULL AND TRIM(thumbnail) != ''"
        ).fetchall():
            if is_bad_stored_path(t):
                bad += 1
    finally:
        conn.close()
    return bad


def _migrate(tmp_path, db: Path, cache_root: Path, dry_run: bool = False):
    backup = tmp_path / "backups"
    args = ["--db", str(db), "--backup-dir", str(backup)]
    if dry_run:
        args.append("--dry-run")
    return migrate.main(args)


# ---------------------------------------------------------------------------
def test_legacy_absolute_migrates_relative_and_renames(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/images/digimon/w/Agumon.png"
    _make_db(
        db, cache_root,
        [{"digimon_id": 1, "remote_url": url,
          "local_path": rf"{LEGACY_ROOT}\digi_00001_Agumon.png"}],
        main_files={"digi_00001_Agumon.png": _real_png()},
    )
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    row = _image_rows(db)[0]
    target = main_rel(1, url)
    assert row["local_path"] == target  # relative + hash-based
    assert row["download_status"] == "downloaded"
    assert not (cache_root / "digi_00001_Agumon.png").exists()  # renamed
    assert (cache_root / target).exists()
    assert _forbidden_count(db) == 0


def test_missing_file_becomes_failed_keeps_remote_url(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/gone.png"
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": url,
               "local_path": rf"{LEGACY_ROOT}\digi_00001_Gone.png"}])
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    row = _image_rows(db)[0]
    assert row["local_path"] is None
    assert row["download_status"] == "failed"
    assert "missing" in (row["failure_reason"] or "")
    assert row["remote_url"] == url  # never touched


def test_already_relative_kept(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/b.png"
    target = main_rel(2, url)
    _make_db(db, cache_root,
             [{"digimon_id": 2, "remote_url": url, "local_path": target}],
             main_files={target: _real_png()})
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    row = _image_rows(db)[0]
    assert row["local_path"] == target
    assert row["download_status"] == "downloaded"


def test_relative_missing_becomes_failed(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    _make_db(db, cache_root,
             [{"digimon_id": 3, "remote_url": "https://x/c.png",
               "local_path": "digi_00003_missing.png"}])
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    row = _image_rows(db)[0]
    assert row["local_path"] is None and row["download_status"] == "failed"


def test_pending_with_existing_file_becomes_downloaded(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/d.png"
    _make_db(db, cache_root,
             [{"digimon_id": 4, "remote_url": url,
               "local_path": rf"{LEGACY_ROOT}\digi_00004_D.png",
               "download_status": "pending"}],
             main_files={"digi_00004_D.png": _real_png()})
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    row = _image_rows(db)[0]
    assert row["download_status"] == "downloaded"
    assert row["local_path"] == main_rel(4, url)


def test_thumbnail_metadata_backfilled(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/Agumon.png"
    png = _real_png(64, 48)
    _make_db(
        db, cache_root,
        [{"digimon_id": 1, "remote_url": url,
          "local_path": rf"{LEGACY_ROOT}\digi_00001_Agumon.png"}],
        main_files={"digi_00001_Agumon.png": png},
        thumb_files={"thumbs/digi_00001.png": _real_png(64, 48)},
    )
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    thumb = _thumb_row(db, 1)
    assert thumb is not None
    assert thumb["local_path"] == "thumbs/digi_00001.png"
    assert thumb["download_status"] == "downloaded"
    assert thumb["width"] == 64 and thumb["height"] == 48
    assert _digimon_thumbnail(db, 1) == "thumbs/digi_00001.png"
    assert _forbidden_count(db) == 0
    # P2: thumbnail is bound to the main image content hash via cache manifest
    import hashlib
    import json

    manifest = json.loads((cache_root / "thumbs" / "manifest.json").read_text("utf-8"))
    assert manifest["items"]["1"]["source_sha256"] == hashlib.sha256(png).hexdigest()
    assert manifest["items"]["1"]["thumb_sha256"] == thumb["sha256"]


def test_mixed_db_no_forbidden_paths_remain(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    _make_db(
        db, cache_root,
        [
            {"digimon_id": 1, "remote_url": "https://x/a.png",
             "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"},
            {"digimon_id": 2, "remote_url": "https://x/b.png",
             "local_path": "digi_00002_missing.png"},  # relative, file absent
            {"digimon_id": 3, "remote_url": r"C:\Windows\evil.png",
             "local_path": r"C:\Windows\evil.png"},  # unlocatable
        ],
        main_files={"digi_00001_A.png": _real_png()},
    )
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    assert _forbidden_count(db) == 0
    statuses = {r["digimon_id"]: r["download_status"]
                for r in _image_rows(db) if r["image_type"] == "main_image"}
    assert statuses[1] == "downloaded"
    assert statuses[2] == "failed"
    assert statuses[3] == "failed"


def test_idempotent(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/a.png"
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": url,
               "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"}],
             main_files={"digi_00001_A.png": _real_png()},
             thumb_files={"thumbs/digi_00001.png": _real_png(64, 48)})
    assert _migrate(tmp_path, db, cache_root) == 0
    first = [tuple(r) for r in _image_rows(db)]
    files_first = sorted(p.name for p in cache_root.iterdir() if p.is_file())
    assert _migrate(tmp_path, db, cache_root) == 0
    assert [tuple(r) for r in _image_rows(db)] == first
    files_second = sorted(p.name for p in cache_root.iterdir() if p.is_file())
    assert files_first == files_second


def test_integrity_failure_exits_1(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": "https://x/a.png",
               "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"}],
             main_files={"digi_00001_A.png": _real_png()})
    monkeypatch.setattr(migrate, "verify_integrity", lambda db: False)
    assert _migrate(tmp_path, db, cache_root) == 1
    assert _image_rows(db)[0]["local_path"] is not None  # untouched


def test_backup_failure_exits_1_and_changes_nothing(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": "https://x/a.png",
               "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"}],
             main_files={"digi_00001_A.png": _real_png()})
    before = _image_rows(db)[0]["local_path"]

    def boom(**kwargs):
        raise RuntimeError("no backup dir")

    monkeypatch.setattr(migrate, "create_backup", boom)
    assert _migrate(tmp_path, db, cache_root) == 1
    assert _image_rows(db)[0]["local_path"] == before  # unchanged


def test_cache_root_absent_all_absolute_become_failed(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"  # no files on disk
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": "https://x/a.png",
               "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"},
              {"digimon_id": 2, "remote_url": "https://x/b.png",
               "local_path": rf"{LEGACY_ROOT}\digi_00002_B.png"}])
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    rows = _image_rows(db)
    assert all(r["download_status"] == "failed" for r in rows)
    assert all(r["local_path"] is None for r in rows)


def test_dry_run_changes_nothing(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": "https://x/a.png",
               "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"}],
             main_files={"digi_00001_A.png": _real_png()})
    before = _image_rows(db)[0]["local_path"]
    rc = _migrate(tmp_path, db, cache_root, dry_run=True)
    assert rc == 0
    assert _image_rows(db)[0]["local_path"] == before
    assert (cache_root / "digi_00001_A.png").exists()  # no rename
    assert not (tmp_path / "backups").exists()  # no backup written


def test_unlocatable_absolute_becomes_failed(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    _make_db(db, cache_root,
             [{"digimon_id": 1, "remote_url": "https://x/a.png",
               "local_path": r"C:\Windows\system32\evil.png"}])
    rc = _migrate(tmp_path, db, cache_root)
    assert rc == 0
    row = _image_rows(db)[0]
    assert row["local_path"] is None and row["download_status"] == "failed"
    assert "unlocatable" in (row["failure_reason"] or "")

# ---------------------------------------------------------------------------
# Helium P0/P1: --dry-run is read-only; shared legacy files are mapped once.
# ---------------------------------------------------------------------------
def test_dry_run_writes_nothing_and_keeps_old_schema(tmp_path):
    import hashlib

    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    legacy = LEGACY_ROOT + r"\old.png"
    _make_db(db, cache_root, [{"digimon_id": 1, "remote_url": "https://x/a.png",
                               "local_path": legacy}],
             main_files={"old.png": _real_png()})
    # emulate an older schema version: dry-run must NOT migrate it
    conn = _sqlite(db)
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()
    before = hashlib.sha256(db.read_bytes()).hexdigest()

    rc = migrate._run(db, dry_run=True, backup_dir=tmp_path / "backups")
    assert rc == 0
    after = hashlib.sha256(db.read_bytes()).hexdigest()
    assert after == before
    conn = _sqlite(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    conn.close()
    assert not (tmp_path / "backups").exists()
    assert not (tmp_path / ".sync.lock").exists()
    assert cache_root.is_dir() and (cache_root / "old.png").exists()


def test_shared_legacy_file_maps_both_rows_to_the_renamed_file(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    legacy = LEGACY_ROOT + r"\shared.png"
    url1, url2 = "https://digi-api.com/a.png", "https://digi-api.com/b.png"
    _make_db(db, cache_root, [
        {"digimon_id": 1, "remote_url": url1, "local_path": legacy},
        {"digimon_id": 2, "remote_url": url2, "local_path": legacy},
    ], main_files={"shared.png": _real_png()})

    rc = migrate._run(db, dry_run=False, backup_dir=tmp_path / "backups" / "b")
    assert rc == 0
    rows = [r for r in _image_rows(db) if r["image_type"] == "main_image"]
    assert len(rows) == 2
    expected = main_rel(1, url1)
    for r in rows:
        assert r["download_status"] == "downloaded", r["failure_reason"]
        assert r["local_path"] == expected
    assert (cache_root / expected).is_file()
    assert not (cache_root / "shared.png").exists()  # renamed once


def _db_dump(db: Path) -> list[str]:
    import sqlite3 as _sq

    c = _sq.connect(db)
    try:
        return list(c.iterdump())
    finally:
        c.close()


def _tree_hashes(root: Path) -> dict[str, str]:
    import hashlib

    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    } if root.exists() else {}


def test_repeated_migration_compares_thumbnail_bytes_manifest_and_backups(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/a.png"
    png = _real_png(64, 48)
    _make_db(
        db, cache_root,
        [{"digimon_id": 1, "remote_url": url,
          "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"}],
        main_files={"digi_00001_A.png": png},
    )
    assert _migrate(tmp_path, db, cache_root) == 0
    rows1 = [tuple(r) for r in _image_rows(db)]
    dump1 = _db_dump(db)
    tree1 = _tree_hashes(cache_root)
    thumb1 = (cache_root / "thumbs" / "digi_00001.png").read_bytes()
    manifest1 = (cache_root / "thumbs" / "manifest.json").read_bytes()
    backups1 = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups1) == 1

    assert _migrate(tmp_path, db, cache_root) == 0
    assert [tuple(r) for r in _image_rows(db)] == rows1
    assert _db_dump(db) == dump1
    assert _tree_hashes(cache_root) == tree1
    assert (cache_root / "thumbs" / "digi_00001.png").read_bytes() == thumb1
    assert (cache_root / "thumbs" / "manifest.json").read_bytes() == manifest1
    backups2 = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups2) == 2 and set(backups1) < set(backups2)


def test_migration_backup_failure_preserves_all_db_records_files_and_lock(tmp_path, monkeypatch):
    from pipeline.core.lock import SyncLock, db_lock_path

    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    url = "https://digi-api.com/x/a.png"
    _make_db(
        db, cache_root,
        [{"digimon_id": 1, "remote_url": url,
          "local_path": rf"{LEGACY_ROOT}\digi_00001_A.png"}],
        main_files={"digi_00001_A.png": _real_png(64, 48)},
    )
    dump_before = _db_dump(db)
    tree_before = _tree_hashes(cache_root)
    def fail_backup(**kwargs):
        raise OSError("simulated backup failure")
    monkeypatch.setattr(migrate, "create_backup", fail_backup)
    assert _migrate(tmp_path, db, cache_root) == 1
    assert _db_dump(db) == dump_before
    assert _tree_hashes(cache_root) == tree_before
    assert not (tmp_path / "backups").exists()
    # lock was released after failure
    with SyncLock(db_lock_path(db)):
        pass
