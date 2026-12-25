"""P2 backup manifest/identity/TOCTOU/prune and publish/sync P0 gate tests.

All data is synthetic and confined to pytest temp directories; no real DB,
APK, image cache or network is touched.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import pipeline.core.lock as lock_mod
import scripts.sync_data as sync_data
from pipeline.core import backup as backup_mod
from pipeline.core.backup import (
    BACKUP_MANIFEST,
    CORE_FILES,
    BackupError,
    create_backup,
    prune_backups,
    restore_backup,
    validate_backup,
)
from pipeline.core.manifest import build_manifest, manifest_path_for, read_manifest, write_manifest
from pipeline.core.schema import SCHEMA_VERSION, connect_readonly
from pipeline.core.sync_state import SyncState
from tests.conftest import _mk, build_fixture_db
from tests.integration.test_p0_publish_and_migrate import FakeAdapter


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _baseline_db(tmp_path: Path, name: str = "digidex.sqlite") -> tuple[Path, Path, Path, Path]:
    db = tmp_path / name
    conn = build_fixture_db(db)
    conn.execute(
        """INSERT INTO sync_run(run_id, started_at, finished_at, status, sources, note, snapshot_date)
           VALUES('run-test-1','2026-08-15T00:00:00+00:00','2026-08-15T00:00:05+00:00',
                  'ok','dapi',NULL,'2026-08-15')"""
    )
    conn.execute(
        """INSERT INTO source_sync(source, run_id, last_seen_at, started_at, finished_at, status,
               records, parsed_count, failed_count, raw_completeness, content_hash, payload_hash, error_summary)
           VALUES('dapi','run-test-1','2026-08-15T00:00:00+00:00','2026-08-15T00:00:00+00:00',
                  '2026-08-15T00:00:05+00:00','ok',6,6,0,1,'hash1','hash1',NULL)"""
    )
    conn.commit()
    conn.close()
    state = SyncState(tmp_path / ".sync_state.json")
    state.set("sync_data", sources=["dapi"], run_id="run-test-1", snapshot_date="2026-08-15")
    state.set("dapi", content_hash="hash1", payload_hash="hash1", records=6)
    state.save()
    manifest_path = tmp_path / ".publish_manifest.json"
    write_manifest(build_manifest(
        run_id="run-test-1", snapshot_date="2026-08-15", sources=["dapi"],
        db_sha256=None, report_sha256=None, schema_version=SCHEMA_VERSION,
        image_stage="skipped", is_incremental_baseline=True, state_committed=True,
    ), manifest_path)
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "data-quality.json").write_text(
        json.dumps({"issue_counts": {"error": 0}, "db_sha256": _sha(db)}), "utf-8"
    )
    (reports / "data-quality.md").write_text("# ok", "utf-8")
    return db, tmp_path / ".sync_state.json", manifest_path, reports


def _make_backup(tmp_path: Path, out_name: str = "b1", **overrides) -> Path:
    base = tmp_path / f"src-{out_name}"
    base.mkdir(exist_ok=True)
    db, state, manifest, reports = _baseline_db(base)
    out = tmp_path / "backups" / out_name
    create_backup(
        db_path=db, out_dir=out, state_path=state, manifest_path=manifest,
        reports_dir=reports, **overrides,
    )
    return out


def _edit_meta(backup_dir: Path, mutator) -> None:
    meta_path = backup_dir / BACKUP_MANIFEST
    meta = json.loads(meta_path.read_text("utf-8"))
    mutator(meta)
    meta_path.write_text(json.dumps(meta), "utf-8")


def test_validate_backup_strict_manifest_negative_cases(tmp_path):
    valid = _make_backup(tmp_path, "valid")
    info = validate_backup(valid)
    assert info["schema_version"] == SCHEMA_VERSION
    assert info["database_sha256"] == _sha(valid / CORE_FILES["database"])

    cases = []

    def add(name, fn):
        cases.append((name, fn))

    add("null_database_sha", lambda m: m.__setitem__("database_sha256", None))
    add("empty_database_sha", lambda m: m.__setitem__("database_sha256", ""))
    add("nonhex_database_sha", lambda m: m.__setitem__("database_sha256", "z" * 64))
    add("empty_file_sha", lambda m: m["files"]["report_json"].__setitem__("sha256", ""))
    add("null_file_sha", lambda m: m["files"]["report_json"].__setitem__("sha256", None))
    add("bool_file_size", lambda m: m["files"]["report_json"].__setitem__("size", True))
    add("path_traversal", lambda m: m["files"]["report_json"].__setitem__("path", "../x"))
    add("missing_role_unaccounted", lambda m: m["files"].pop("report_json"))
    add("unknown_role", lambda m: m["files"].__setitem__("extra", {"path": "x", "size": 1, "sha256": "0" * 64}))
    add("missing_role_but_file_exists", lambda m: m["missing_files"].append("report_json"))
    add("bool_schema_version", lambda m: m.__setitem__("schema_version", True))
    add("str_schema_version", lambda m: m.__setitem__("schema_version", str(SCHEMA_VERSION)))
    add("negative_schema_version", lambda m: m.__setitem__("schema_version", -1))
    add("missing_schema_version", lambda m: m.pop("schema_version"))
    add("none_schema_version", lambda m: m.__setitem__("schema_version", None))
    add("schema_version_mismatch", lambda m: m.__setitem__("schema_version", 0))
    add("future_schema_version", lambda m: m.__setitem__("schema_version", 999))
    add("bool_database_size", lambda m: m.__setitem__("database_size", True))
    add("zero_database_size", lambda m: m.__setitem__("database_size", 0))
    add("missing_logical_identity", lambda m: m.pop("logical_identity"))
    add("tampered_logical_identity", lambda m: m["logical_identity"].__setitem__("digest", "0" * 64))
    add("bool_includes_images", lambda m: m.__setitem__("includes_images", "yes"))
    add("includes_images_without_dir", lambda m: m.__setitem__("includes_images", True))
    add("snapshot_date_mismatch", lambda m: m.__setitem__("snapshot_date", "1999-01-01"))
    add("run_id_mismatch", lambda m: m.__setitem__("run_id", "other-run"))
    add("sources_mismatch", lambda m: m.__setitem__("sources", ["official"]))
    add("sources_not_list", lambda m: m.__setitem__("sources", "dapi"))
    add("missing_files_not_list", lambda m: m.__setitem__("missing_files", {}))

    for name, fn in cases:
        bad = tmp_path / "bad" / name
        bad.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(valid, bad)
        _edit_meta(bad, fn)
        with pytest.raises(BackupError, match=".") as exc:
            validate_backup(bad)
        assert str(exc.value), name

    # supervisor synthetic legacy/forged manifests: no hash/files evidence
    forged = tmp_path / "forged"
    forged.mkdir()
    (forged / "digidex.sqlite").write_bytes((valid / CORE_FILES["database"]).read_bytes())
    (forged / BACKUP_MANIFEST).write_text(
        json.dumps({"version": 1, "files": {}, "database_sha256": None}), "utf-8"
    )
    with pytest.raises(BackupError):
        validate_backup(forged)
    # legacy DB user_version=999 with forged manifest claiming schema_version=1
    forged2 = tmp_path / "forged2"
    forged2.mkdir()
    c = sqlite3.connect(forged2 / "digidex.sqlite")
    c.execute("PRAGMA user_version=999")
    c.execute("CREATE TABLE digimon(id INTEGER PRIMARY KEY, canonical_slug TEXT)")
    c.execute("INSERT INTO digimon(canonical_slug) VALUES('a')")
    c.commit()
    c.close()
    (forged2 / BACKUP_MANIFEST).write_text(json.dumps({
        "version": 1, "schema_version": 1, "files": {}, "database_sha256": None,
        "database_size": 8192, "snapshot_date": None, "sources": [],
    }), "utf-8")
    with pytest.raises(BackupError):
        validate_backup(forged2)


def test_validate_backup_identity_catches_same_version_table_length_fork(tmp_path):
    backup = _make_backup(tmp_path, "fork")
    db_copy = backup / CORE_FILES["database"]
    # Change one row's value keeping schema/table names/row count/file size.
    c = sqlite3.connect(db_copy)
    row = c.execute("SELECT id, name_en, length(name_en) FROM digimon ORDER BY id LIMIT 1").fetchone()
    c.execute("UPDATE digimon SET name_en=? WHERE id=?", ["X" * row[2], row[0]])
    c.commit()
    c.close()
    new_sha = _sha(db_copy)
    # attacker updates strict hash/size fields but not the logical identity
    _edit_meta(backup, lambda m: (
        m.__setitem__("database_sha256", new_sha),
        m["files"]["database"].__setitem__("sha256", new_sha),
        m["files"]["database"].__setitem__("size", db_copy.stat().st_size),
        m.__setitem__("database_size", db_copy.stat().st_size),
    ))
    with pytest.raises(BackupError, match="logical_identity"):
        validate_backup(backup)


def test_validate_backup_accepts_and_requires_zero_schema_version_explicitly(tmp_path):
    db = tmp_path / "bare.sqlite"
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version=0")
    c.execute("CREATE TABLE digimon(id INTEGER PRIMARY KEY, canonical_slug TEXT)")
    c.execute("INSERT INTO digimon(canonical_slug) VALUES('a')")
    c.commit()
    c.close()
    out = tmp_path / "backups" / "bare"
    create_backup(db_path=db, out_dir=out, lock=False)
    meta = json.loads((out / BACKUP_MANIFEST).read_text("utf-8"))
    assert meta["schema_version"] == 0
    info = validate_backup(out)
    assert info["schema_version"] == 0
    for mutate in (
        lambda m: m.pop("schema_version"),
        lambda m: m.__setitem__("schema_version", None),
        lambda m: m.__setitem__("schema_version", False),
    ):
        bad = tmp_path / "bad-zero"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(out, bad)
        _edit_meta(bad, mutate)
        with pytest.raises(BackupError):
            validate_backup(bad)


def test_restore_revalidates_same_candidate_before_commit_toctou(tmp_path, monkeypatch):
    backup = _make_backup(tmp_path, "toctou")
    # A second, independently valid backup with different DB content/identity.
    src2 = tmp_path / "src-b2"
    src2.mkdir()
    db2, state2, manifest2, reports2 = _baseline_db(src2)
    c = sqlite3.connect(db2)
    c.execute("UPDATE digimon SET profile_en='different content' WHERE canonical_slug='agumon'")
    c.commit()
    c.close()
    (reports2 / "data-quality.json").write_text(
        json.dumps({"issue_counts": {"error": 0}, "db_sha256": _sha(db2)}), "utf-8"
    )
    other = tmp_path / "backups" / "other"
    create_backup(db_path=db2, out_dir=other, state_path=state2,
                  manifest_path=manifest2, reports_dir=reports2)
    assert validate_backup(other)["database_sha256"] != validate_backup(backup)["database_sha256"]
    target = tmp_path / "live" / "digidex.sqlite"
    real_sync_lock = lock_mod.sync_lock

    @contextmanager
    def mutating_lock(path):
        # Swap in another *valid* backup after staging/validation, before the
        # locked commit: fresh validation passes but evidence identity differs,
        # so the TOCTOU evidence-signature check must refuse it.
        shutil.rmtree(backup)
        shutil.copytree(other, backup)
        with real_sync_lock(path) as lock:
            yield lock

    monkeypatch.setattr(lock_mod, "sync_lock", mutating_lock)
    with pytest.raises(BackupError, match="changed between validation and restore commit"):
        restore_backup(backup, db_path=target,
                       state_path=target.parent / ".sync_state.json",
                       manifest_path=target.parent / ".publish_manifest.json",
                       reports_dir=target.parent / "reports")
    assert not target.exists()
    if target.parent.exists():
        assert not list(target.parent.glob(".*restore-*.tmp"))
    assert not (target.parent / ".sync_state.json").exists()


def test_prune_keep_exact_always_kept_and_counts_real_deletions(tmp_path, monkeypatch, caplog):
    root = tmp_path / "backups"
    root.mkdir()
    names = ["backup-c-newest", "backup-b-mid", "backup-a-old-exact"]
    for n in names:
        d = root / n
        d.mkdir()
        (d / BACKUP_MANIFEST).write_text("{}", "utf-8")
    keep_exact = root / "backup-a-old-exact"
    real_rmtree = shutil.rmtree

    def failing_rmtree(path, *a, **k):
        if Path(path).name == "backup-b-mid":
            raise OSError("simulated prune failure")
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(backup_mod.shutil, "rmtree", failing_rmtree)
    with caplog.at_level("ERROR"):
        removed = prune_backups(root, keep=2, keep_exact=keep_exact)
    assert removed == []  # only candidate failed; never reported as removed
    assert keep_exact.exists() and (root / "backup-c-newest").exists()
    assert (root / "backup-b-mid").exists()  # failed deletion kept
    assert "could not prune backup" in caplog.text

    # without failure: keep_exact (oldest name) retained + newest other retained
    monkeypatch.setattr(backup_mod.shutil, "rmtree", real_rmtree)
    removed2 = prune_backups(root, keep=2, keep_exact=keep_exact)
    assert [p.name for p in removed2] == ["backup-b-mid"]
    assert keep_exact.exists() and (root / "backup-c-newest").exists()
    assert not (root / "backup-b-mid").exists()


# ---------------------------------------------------------------------------
# sync / publish gates
# ---------------------------------------------------------------------------
class _SlowAdapter(FakeAdapter):
    def __init__(self, records, barrier_file: Path | None = None, hold: float = 0.0):
        super().__init__(records)
        self._barrier = barrier_file
        self._hold = hold

    def fetch(self, fetcher, force=False):
        if self._barrier is not None:
            deadline = time.time() + 20
            while not self._barrier.exists():
                if time.time() > deadline:
                    raise TimeoutError("barrier timeout")
                time.sleep(0.02)
        if self._hold:
            time.sleep(self._hold)
        return self.records


def _run_sync(reports: Path, records, extra=None) -> int:
    return sync_data.run(
        ["--sources", "dapi", *(extra or [])],
        loader=lambda name: FakeAdapter(records if name == "dapi" else []),
        reports_dir=reports,
    )


def _recv(profile="v1"):
    return [_mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, profile_en=profile)]


@pytest.fixture
def published(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    reports = tmp_path / "reports"
    assert _run_sync(reports, _recv("v1")) == 0
    return db, reports


def test_existing_snapshot_with_unrecoverable_source_set_refused(published, tmp_path, caplog):
    db, reports = published
    # Remove the durable state + DB run history: the source set is now unknown
    # for an existing formal snapshot.
    state_path = tmp_path / ".sync_state.json"
    state_path.unlink()
    c = sqlite3.connect(db)
    c.execute("DELETE FROM source_sync")
    c.execute("DELETE FROM sync_run")
    c.commit()
    c.close()
    before_db = _sha(db)
    before_manifest = manifest_path_for(db).read_bytes()
    before_report = (reports / "data-quality.json").read_bytes()
    with caplog.at_level("ERROR"):
        rc = _run_sync(reports, _recv("v2"))
    assert rc == 1
    assert "cannot be recovered" in caplog.text
    assert _sha(db) == before_db
    assert manifest_path_for(db).read_bytes() == before_manifest
    assert (reports / "data-quality.json").read_bytes() == before_report
    assert not state_path.exists()


def test_recovery_rejects_residual_stale_report_even_with_matching_manifest_hash(published, tmp_path, caplog):
    db, reports = published
    report_path = reports / "data-quality.json"
    stale = json.loads(report_path.read_text("utf-8"))
    stale["db_sha256"] = "0" * 64  # residual report from another content hash
    report_path.write_text(json.dumps(stale), "utf-8")
    mpath = manifest_path_for(db)
    m = read_manifest(mpath)
    m["report_sha256"] = _sha(report_path)  # manifest hash matches the stale report
    write_manifest(m, mpath)
    state_path = tmp_path / ".sync_state.json"
    state_path.unlink()
    before_manifest = mpath.read_bytes()
    before_report = report_path.read_bytes()
    with caplog.at_level("ERROR"):
        rc = _run_sync(reports, _recv("v1"))
    assert rc == 1
    assert "does not match database sha" in caplog.text or "residual" in caplog.text
    assert not state_path.exists()
    assert mpath.read_bytes() == before_manifest
    assert report_path.read_bytes() == before_report


def test_publish_refuses_unresolved_migration_residue(published, tmp_path, caplog):
    db, reports = published
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE source_sync_old(source TEXT)")
    c.commit()
    c.close()
    before_db = _sha(db)
    before_manifest = manifest_path_for(db).read_bytes()
    before_state = (tmp_path / ".sync_state.json").read_bytes()
    with caplog.at_level("ERROR"):
        rc = _run_sync(reports, _recv("v2"))
    assert rc == 1
    assert "source_sync_old" in caplog.text or "residue" in caplog.text
    assert _sha(db) == before_db
    assert manifest_path_for(db).read_bytes() == before_manifest
    assert (tmp_path / ".sync_state.json").read_bytes() == before_state


def _spawn_worker(code: str, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        cwd=str(Path(__file__).resolve().parents[2]),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_publish_detects_real_process_target_file_exchange(published, tmp_path, monkeypatch, caplog):
    db, reports = published
    swapped = tmp_path / "swapped.sqlite"
    shutil.copy2(db, swapped)
    # make swapped distinguishable without changing schema validity
    c = sqlite3.connect(swapped)
    c.execute("UPDATE digimon SET name_en='Swappedmon' WHERE canonical_slug='agumon'")
    c.commit()
    c.close()
    swapped_bytes = swapped.read_bytes()
    signal = tmp_path / "signal"
    done = tmp_path / "done"
    child_code = (
        "import os,sys,time\n"
        "sig,done,src,dst=sys.argv[1:5]\n"
        "deadline=time.time()+20\n"
        "while not os.path.exists(sig):\n"
        "    if time.time()>deadline: sys.exit(2)\n"
        "    time.sleep(0.01)\n"
        "os.replace(src,dst)\n"
        "open(done,'w').write('ok')\n"
    )
    child = _spawn_worker(child_code, str(signal), str(done), str(swapped), str(db))
    real_quiesce = sync_data._quiesce_target_for_replace

    def quiesce_then_exchange(target):
        fp = real_quiesce(target)
        signal.write_text("go", "utf-8")
        deadline = time.time() + 20
        while not done.exists():
            if time.time() > deadline:
                raise TimeoutError("swap child timeout")
            time.sleep(0.01)
        return fp

    monkeypatch.setattr(sync_data, "_quiesce_target_for_replace", quiesce_then_exchange)
    before_manifest = manifest_path_for(db).read_bytes()
    with caplog.at_level("ERROR"):
        rc = _run_sync(reports, _recv("v2"))
    out, err = child.communicate(timeout=20)
    assert child.returncode == 0, (out, err)
    assert rc == 1
    assert "changed between quiescence check and atomic replace" in caplog.text
    # the externally exchanged file was not overwritten by our publish
    assert db.read_bytes() == swapped_bytes
    assert manifest_path_for(db).read_bytes() == before_manifest


def test_real_two_process_uncheckpointed_wal_publish_refused(published, tmp_path, caplog):
    db, reports = published
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    writer_code = (
        "import sqlite3,sys,time\n"
        "db,ready,release=sys.argv[1:4]\n"
        "c=sqlite3.connect(db)\n"
        "c.execute('PRAGMA journal_mode=WAL')\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute(\"INSERT INTO digimon(canonical_slug) VALUES('wal-race')\")\n"
        "c.commit()\n"
        "open(ready,'w').write('ok')\n"
        "deadline=time.time()+30\n"
        "while not __import__('os').path.exists(release):\n"
        "    if time.time()>deadline: break\n"
        "    time.sleep(0.02)\n"
        "c.close()\n"
    )
    child = _spawn_worker(writer_code, str(db), str(ready), str(release))
    deadline = time.time() + 20
    while not ready.exists():
        assert time.time() < deadline, "writer did not commit"
        time.sleep(0.02)
    wal = Path(str(db) + "-wal")
    assert wal.exists() and wal.stat().st_size > 0
    before_db = _sha(db)
    before_manifest = manifest_path_for(db).read_bytes()
    try:
        with caplog.at_level("ERROR"):
            rc = _run_sync(reports, _recv("v2"))
        assert rc == 1
        assert "unhandled WAL" in caplog.text or "busy" in caplog.text or "locked" in caplog.text
        assert _sha(db) == before_db  # main file untouched
        assert manifest_path_for(db).read_bytes() == before_manifest
        assert wal.exists() and wal.stat().st_size > 0  # never unlinked to bypass
    finally:
        release.write_text("go", "utf-8")
        out, err = child.communicate(timeout=20)
        assert child.returncode == 0, (out, err)


def test_real_two_process_write_race_serialized_by_sync_lock(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    reports = tmp_path / "reports"
    go = tmp_path / "go"
    worker_code = (
        "import os,sys,time\n"
        "sys.path.insert(0, os.getcwd())\n"
        "import scripts.sync_data as s\n"
        "from tests.conftest import _mk\n"
        "recs=[_mk('agumon','Agumon','アグモン','亚古兽',dapi_id=1)]\n"
        "class A:\n"
        "    fetch_report={'raw_completeness': True}\n"
        "    def __init__(self, recs, go): self.recs=recs; self.go=go\n"
        "    def fetch(self, fetcher, force=False):\n"
        "        deadline=time.time()+20\n"
        "        while not os.path.exists(self.go):\n"
        "            if time.time()>deadline: raise TimeoutError('barrier')\n"
        "            time.sleep(0.01)\n"
        "        time.sleep(2.5)\n"
        "        return self.recs\n"
        "class L:\n"
        "    def __call__(self, name): return A(recs if name=='dapi' else [], sys.argv[3])\n"
        "from pathlib import Path\n"
        "rc=s.run(['--sources','dapi'], loader=L(), reports_dir=Path(sys.argv[2]))\n"
        "sys.exit(rc)\n"
    )
    w1 = _spawn_worker(worker_code, str(db), str(reports), str(go))
    w2 = _spawn_worker(worker_code, str(db), str(reports), str(go))
    time.sleep(0.4)
    go.write_text("go", "utf-8")
    o1, e1 = w1.communicate(timeout=40)
    o2, e2 = w2.communicate(timeout=40)
    assert sorted([w1.returncode, w2.returncode]) == [0, 1], (o1, e1, o2, e2)
    combined = (e1 or "") + (e2 or "")
    assert "lock" in combined.lower()
    # final DB is a valid published current-schema database from exactly one run
    conn = connect_readonly(db, immutable=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 1
    finally:
        conn.close()
    from pipeline.core.schema import verify_publishable_database

    assert verify_publishable_database(db) is True


def test_publish_partial_requires_independent_partial_ok_flag(published, tmp_path, caplog):
    db, reports = published
    before_db = _sha(db)
    before_manifest = manifest_path_for(db).read_bytes()
    before_state = (tmp_path / ".sync_state.json").read_bytes()
    with caplog.at_level("ERROR"):
        rc = sync_data.run(
            ["--sources", "dapi", "--publish-partial"],
            loader=lambda name: FakeAdapter(_recv("v2") if name == "dapi" else []),
            reports_dir=reports,
        )
    assert rc == 1
    assert "separate from --partial-ok" in caplog.text
    assert _sha(db) == before_db
    assert manifest_path_for(db).read_bytes() == before_manifest
    assert (tmp_path / ".sync_state.json").read_bytes() == before_state


def test_draft_manifest_recovery_rejects_recorded_report_with_wrong_db_hash(published, tmp_path, caplog):
    db, reports = published
    report_path = reports / "data-quality.json"
    data = json.loads(report_path.read_text("utf-8"))
    data["db_sha256"] = "0" * 64  # residual report for different database content
    report_path.write_text(json.dumps(data), "utf-8")
    mpath = manifest_path_for(db)
    m = read_manifest(mpath)
    m["state_committed"] = False
    m["is_incremental_baseline"] = False
    m["report_sha256"] = _sha(report_path)  # hash matches the stale report file
    write_manifest(m, mpath)
    state_path = tmp_path / ".sync_state.json"
    before_state = state_path.read_bytes()
    before_manifest = mpath.read_bytes()
    before_report = report_path.read_bytes()
    with caplog.at_level("ERROR"):
        rc = _run_sync(reports, _recv("v2"))
    assert rc == 1
    assert "residual/stale report" in caplog.text or "does not match database sha" in caplog.text
    assert state_path.read_bytes() == before_state
    assert mpath.read_bytes() == before_manifest
    assert report_path.read_bytes() == before_report
