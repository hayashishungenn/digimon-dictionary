"""P0 publish-gate & image-migration transaction tests (synthetic temp dirs)."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

import scripts.migrate_image_paths as migrate
import scripts.sync_data as sync_data
from pipeline.core.lock import SyncLock, db_lock_path
from pipeline.core.manifest import manifest_path_for
from pipeline.core.schema import connect, connect_readonly, create_schema
from tests.conftest import _mk


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class FakeAdapter:
    def __init__(self, records):
        self.records = records
        self.fetch_report = {"raw_completeness": True}

    def fetch(self, fetcher, force=False):
        return self.records


def _loader(records):
    return lambda name: FakeAdapter(records if name == "dapi" else [])


def _recs(extra_profile: str = "v1"):
    a = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, profile_en=extra_profile)
    b = _mk("greymon", "Greymon", "グレイモン", "暴龙兽", dapi_id=3)
    return [a, b]


@pytest.fixture
def published(tmp_path, monkeypatch):
    """A live published DB + manifest/report created by a real first sync."""
    db = tmp_path / "digidex.sqlite"
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    reports = tmp_path / "reports"
    rc = sync_data.run(["--sources", "dapi"], loader=_loader(_recs()), reports_dir=reports)
    assert rc == 0
    return db, reports


def _run_sync(reports, records=None, extra=None):
    args = ["--sources", "dapi", *(extra or [])]
    return sync_data.run(args, loader=_loader(records or _recs("v2")), reports_dir=reports)


# ---------------------------------------------------------------------------
# P0-5 target quiescence / candidate gates / fault injection
# ---------------------------------------------------------------------------
def test_publish_refuses_unhandled_wal_and_preserves_everything(published, tmp_path):
    db, reports = published
    old_db = _sha(db)
    old_report = (reports / "data-quality.json").read_bytes()
    old_manifest = manifest_path_for(db).read_bytes()
    wal = Path(str(db) + "-wal")
    wal.write_bytes(b"UNPROCESSED-WAL-FRAMES")
    rc = _run_sync(reports)
    assert rc == 1
    assert _sha(db) == old_db
    assert wal.read_bytes() == b"UNPROCESSED-WAL-FRAMES"  # never deleted to bypass
    assert (reports / "data-quality.json").read_bytes() == old_report
    assert manifest_path_for(db).read_bytes() == old_manifest
    assert not (tmp_path / "digidex.candidate.sqlite").exists()


def test_publish_refuses_hot_journal_and_preserves_it(published):
    db, reports = published
    old_db = _sha(db)
    journal = Path(str(db) + "-journal")
    journal.write_bytes(b"HOT-JOURNAL")
    assert _run_sync(reports) == 1
    assert _sha(db) == old_db
    assert journal.read_bytes() == b"HOT-JOURNAL"


def test_publish_refuses_active_reader_and_keeps_target(published):
    db, reports = published
    old_db = _sha(db)
    reader = sqlite3.connect(str(db))
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM digimon").fetchone()
        # make sure a sidecar is held/left by the reader connection
        rc = _run_sync(reports)
    finally:
        reader.rollback()
        reader.close()
    assert rc == 1
    assert _sha(db) == old_db


def test_publish_quiesces_clean_zero_wal_shm_left_by_api_reads(published):
    db, reports = published
    # an API-style read-only open leaves 0-byte WAL + shm behind after close
    ro = connect_readonly(db)
    ro.execute("SELECT COUNT(*) FROM digimon").fetchone()
    ro.close()
    assert Path(str(db) + "-shm").exists()
    rc = _run_sync(reports)
    assert rc == 0
    c = connect_readonly(db, immutable=True)
    try:
        assert c.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 2
    finally:
        c.close()
    assert not any(Path(str(db) + s).exists() for s in ("-wal", "-shm", "-journal"))


def test_publish_refuses_zero_byte_target_without_overwriting(published, monkeypatch):
    db, reports = published
    # simulate target becoming an empty/invalid file before publish
    db.write_bytes(b"")
    rc = _run_sync(reports)
    assert rc == 1
    assert db.read_bytes() == b""
    assert not (Path(str(db) + "-wal")).exists()


def test_publish_replace_failure_keeps_old_db_and_evidence(published, tmp_path, monkeypatch):
    db, reports = published
    old_db = _sha(db)
    old_report = (reports / "data-quality.json").read_bytes()
    old_manifest = manifest_path_for(db).read_bytes()
    old_state = (Path(db).parent / ".sync_state.json").read_bytes()
    real_replace = os.replace

    def failing_replace(src, dst):
        if os.path.normcase(os.path.abspath(str(dst))) == os.path.normcase(os.path.abspath(str(db))):
            raise OSError("simulated replace failure on live DB")
        return real_replace(src, dst)

    monkeypatch.setattr(sync_data.os, "replace", failing_replace)
    assert _run_sync(reports) == 1
    assert _sha(db) == old_db
    assert (reports / "data-quality.json").read_bytes() == old_report
    assert manifest_path_for(db).read_bytes() == old_manifest
    assert (Path(db).parent / ".sync_state.json").read_bytes() == old_state
    assert not (tmp_path / "digidex.candidate.sqlite").exists()


def test_publishable_gate_failure_blocks_publish(published, tmp_path, monkeypatch):
    db, reports = published
    old_db = _sha(db)
    monkeypatch.setattr(sync_data, "verify_publishable_database", lambda *a, **k: False)
    assert _run_sync(reports) == 1
    assert _sha(db) == old_db
    assert not (tmp_path / "digidex.candidate.sqlite").exists()


# ---------------------------------------------------------------------------
# P0-4 migrate_image_paths: lock scope, dry-run side-effect-free, rollback
# ---------------------------------------------------------------------------
def _legacy_migration_db(tmp_path):
    db = tmp_path / "digidex.sqlite"
    cache_root = tmp_path / "images"
    conn = connect(db)
    create_schema(conn)
    conn.execute("INSERT INTO digimon(id, canonical_slug) VALUES(1,'agumon')")
    conn.execute("INSERT INTO digimon(id, canonical_slug) VALUES(2,'greymon')")
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path, download_status)
           VALUES(1,'main_image','https://digi-api.com/a.png',?, 'downloaded')""",
        [r"C:\Users\old\Github\Digimon_Dictionary\data\images\legacy.png"],
    )
    conn.commit()
    conn.close()
    cache_root.mkdir(parents=True)
    from PIL import Image

    Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(cache_root / "legacy.png", format="PNG")
    return db, cache_root


def test_migrate_dry_run_creates_no_sidecars_lock_or_backup(tmp_path):
    db, cache_root = _legacy_migration_db(tmp_path)
    before_files = sorted(p.name for p in tmp_path.rglob("*"))
    assert migrate._run(db, dry_run=True, backup_dir=tmp_path / "backups") == 0
    after_files = sorted(p.name for p in tmp_path.rglob("*"))
    assert after_files == before_files
    assert not any(db.parent.glob("*.sqlite-wal")) and not any(db.parent.glob("*.sqlite-shm"))
    assert not (tmp_path / ".sync.lock").exists()
    assert not (tmp_path / "backups").exists()
    # row still points at the legacy path (nothing applied)
    c = connect_readonly(db, immutable=True)
    try:
        assert c.execute("SELECT local_path FROM digimon_image").fetchone()[0].startswith("C:\\Users")
    finally:
        c.close()


def test_migrate_dry_run_refuses_uncheckpointed_wal_without_touching_it(tmp_path):
    db, cache_root = _legacy_migration_db(tmp_path)
    writer = connect(db)
    writer.execute("INSERT INTO snapshot(snapshot_date) VALUES('2026-12-25')")
    writer.commit()
    wal = Path(str(db) + "-wal")
    assert wal.exists() and wal.stat().st_size > 0
    before = {p.name: _sha(p) for p in tmp_path.iterdir() if p.is_file()}
    try:
        rc = migrate._run(db, dry_run=True, backup_dir=tmp_path / "backups")
        after = {p.name: _sha(p) for p in tmp_path.iterdir() if p.is_file()}
    finally:
        writer.rollback()
        writer.close()
    assert rc == 1
    assert after == before


def test_migrate_refuses_when_sync_lock_is_held(tmp_path):
    db, cache_root = _legacy_migration_db(tmp_path)
    before = _sha(db)
    with SyncLock(db_lock_path(db)):
        rc = migrate._run(db, dry_run=False, backup_dir=tmp_path / "backups")
    assert rc == 1
    assert _sha(db) == before
    assert not (tmp_path / "backups").exists()


def test_migrate_failure_rolls_back_db_and_file_renames(tmp_path, monkeypatch):
    db, cache_root = _legacy_migration_db(tmp_path)
    legacy_file = cache_root / "legacy.png"
    legacy_bytes = legacy_file.read_bytes()
    before_rows = connect_readonly(db, immutable=True).execute(
        "SELECT id, local_path, download_status FROM digimon_image ORDER BY id"
    ).fetchall()
    before_hashes = [tuple(r) for r in before_rows]
    before_db_sha = _sha(db)

    def boom(*a, **k):
        raise OSError("injected thumbnail stage failure")

    monkeypatch.setattr("scripts.download_images.ensure_thumbnails", boom)
    rc = migrate._run(db, dry_run=False, backup_dir=tmp_path / "backups")
    assert rc == 1
    # DB rollback: original relative path/status unchanged
    c = connect_readonly(db, immutable=True)
    try:
        after = [tuple(r) for r in c.execute(
            "SELECT id, local_path, download_status FROM digimon_image ORDER BY id"
        ).fetchall()]
    finally:
        c.close()
    assert after == before_hashes
    # original file restored at legacy name; renamed file removed
    assert legacy_file.read_bytes() == legacy_bytes
    assert list(cache_root.glob("digi_00001_*")) == []
    # no new thumbnail files left from the failed run
    thumbs = cache_root / "thumbs"
    assert not thumbs.exists() or list(thumbs.glob("*")) == []
    # backup was created before the mutation attempt and retained
    assert list((tmp_path / "backups").glob("backup-*")) or list((tmp_path / "backups").iterdir())
    # main DB bytes unchanged after rollback/close (no committed WAL)
    assert _sha(db) == before_db_sha


def test_migrate_backup_failure_or_unwritable_aborts_before_changes(tmp_path, monkeypatch):
    db, cache_root = _legacy_migration_db(tmp_path)
    before_db = _sha(db)
    before_file = (cache_root / "legacy.png").read_bytes()

    def fail_backup(**kwargs):
        raise PermissionError("simulated unwritable backup destination")

    monkeypatch.setattr(migrate, "create_backup", fail_backup)
    rc = migrate._run(db, dry_run=False, backup_dir=tmp_path / "unwritable")
    assert rc == 1
    assert _sha(db) == before_db
    assert (cache_root / "legacy.png").read_bytes() == before_file
    assert list(cache_root.glob("digi_00001_*")) == []
    c = connect_readonly(db, immutable=True)
    try:
        assert c.execute("SELECT local_path FROM digimon_image").fetchone()[0].startswith("C:\\Users")
    finally:
        c.close()
