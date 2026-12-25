"""P3 sync_state / sync_data safety regressions (synthetic temp DBs only)."""
from __future__ import annotations

import json
import logging
import sqlite3

import pytest

import scripts.sync_data as sync_data
from pipeline.core.manifest import build_manifest, manifest_path_for, read_manifest, write_manifest
from pipeline.core.schema import SCHEMA_VERSION, connect, connect_readonly, create_schema
from pipeline.core.sync_state import SyncState
from tests.conftest import _mk


class FakeAdapter:
    def __init__(self, records, error=None, fetch_report=None):
        self.records = records
        self.error = error
        self.fetch_report = fetch_report

    def fetch(self, fetcher, force=False):
        if self.error is not None:
            raise self.error
        return self.records


def _loader(records, error=None, fetch_report=None):
    def load(name):
        if name == "dapi":
            return FakeAdapter(records, error, fetch_report)
        return FakeAdapter([], None, None)
    return load


def _recs(profile="v1"):
    return [
        _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, profile_en=profile),
        _mk("greymon", "Greymon", "グレイモン", "暴龙兽", dapi_id=3),
    ]


@pytest.fixture
def published(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    reports = tmp_path / "reports"
    rc = sync_data.run(["--sources", "dapi"], loader=_loader(_recs("v1")), reports_dir=reports)
    assert rc == 0
    return db, reports


def _run_sync(reports, records=None, extra=None, loader=None):
    return sync_data.run(
        ["--sources", "dapi", *(extra or [])],
        loader=loader or _loader(records or _recs("v2")),
        reports_dir=reports,
    )


def test_sync_state_malformed_entries_are_isolated(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "a": None,
        "b": {"records": "invalid"},
        "c": {"records": True},
        "d": [1, 2],
        "e": "str",
        "valid": {"content_hash": "h1", "records": 3},
        "badhash": {"content_hash": 5, "records": 1},
    }), encoding="utf-8")
    st = SyncState(path)
    assert st.unchanged("a", "x") is False
    assert st.previous_records("b") == 0
    assert st.previous_records("c") == 0
    assert st.previous_records("d") == 0
    assert st.previous_records("e") == 0
    assert st.unchanged("valid", "h1") is True
    assert st.previous_records("valid") == 3
    assert st.unchanged("badhash", "x") is False


def test_sync_state_concurrent_saves_keep_valid_json(tmp_path):
    import threading

    path = tmp_path / "state.json"
    errors = []

    def worker(idx):
        try:
            for n in range(15):
                st = SyncState(path)
                st.set("sync_data", sources=["dapi"], run_id=f"r-{idx}-{n}", snapshot_date="2026-01-01")
                st.set(f"s{idx}", records=n, content_hash=f"h{n}")
                st.save()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    data = json.loads(path.read_text("utf-8"))
    assert isinstance(data, dict) and data["sync_data"]["sources"] == ["dapi"]
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_reconcile_manifest_boolean_matrix(tmp_path):
    db = tmp_path / "digidex.sqlite"
    c = connect(db)
    create_schema(c)
    c.execute("INSERT INTO digimon(canonical_slug) VALUES('a')")
    c.execute(
        """INSERT INTO sync_run(run_id, started_at, finished_at, status, sources, snapshot_date)
           VALUES('run-1','2026-01-01T00:00:00+00:00','2026-01-01T00:00:01+00:00','ok','dapi','2026-01-01')"""
    )
    c.execute(
        """INSERT INTO source_sync(source, run_id, status, records, content_hash, payload_hash)
           VALUES('dapi','run-1','ok',1,'h','h')"""
    )
    c.commit()
    c.close()
    mpath = manifest_path_for(db)
    for committed, baseline, expected_default, expected_draft in (
        (True, True, True, True),
        (True, False, False, False),
        (False, True, False, True),
        (False, False, False, True),
    ):
        write_manifest(build_manifest(
            run_id="run-1", snapshot_date="2026-01-01", sources=["dapi"],
            db_sha256=None, report_sha256=None, schema_version=SCHEMA_VERSION,
            image_stage="skipped", is_incremental_baseline=baseline,
            state_committed=committed,
        ), mpath)
        st = SyncState(tmp_path / f"s-{committed}-{baseline}.json")
        assert st.reconcile_from_db(db) is expected_default, (committed, baseline)
        st2 = SyncState(tmp_path / f"d-{committed}-{baseline}.json")
        assert st2.reconcile_from_db(db, allow_draft=True) is expected_draft, (committed, baseline)
    # partial note draft is rejected even in recovery mode
    write_manifest(build_manifest(
        run_id="run-1", snapshot_date="2026-01-01", sources=["dapi"],
        db_sha256=None, report_sha256=None, schema_version=SCHEMA_VERSION,
        image_stage="skipped", is_incremental_baseline=False,
        state_committed=False, notes="partial",
    ), mpath)
    st3 = SyncState(tmp_path / "partial.json")
    assert st3.reconcile_from_db(db, allow_draft=True) is False


def test_fetch_sources_completeness_missing_and_batch_isolation(tmp_path, monkeypatch):
    state = SyncState(tmp_path / "state.json")
    records = _recs()
    # raw_completeness missing + expected_count mismatch must fail
    _, failures, _ = sync_data._fetch_sources(
        ["dapi"], None, False, state,
        _loader(records, fetch_report={"expected_count": 5}),
        persist_raw=False,
    )
    assert "dapi" in failures

    # multi-source partial failure must not overwrite raw offline inputs
    saved = []
    import pipeline.sources.base as base_mod

    monkeypatch.setattr(base_mod, "save_records", lambda name, recs: saved.append(name))
    def loader_two(name):
        if name == "dapi":
            return FakeAdapter(records, None, {"raw_completeness": True, "expected_count": len(records)})
        return FakeAdapter([], RuntimeError("official down"), {"raw_completeness": False})
    rbs, fails, _ = sync_data._fetch_sources(
        ["dapi", "official"], None, False, state, loader_two, persist_raw=True
    )
    assert "dapi" in rbs and "official" in fails
    assert saved == []  # previous complete raw batch preserved

    # hash failure after fetch leaves source in failures only (never both maps)
    orig_hash = sync_data._records_hash
    def boom(recs):
        raise ValueError("hash failure")
    monkeypatch.setattr(sync_data, "_records_hash", boom)
    rbs2, fails2, _ = sync_data._fetch_sources(
        ["dapi"], None, False, state, _loader(records), persist_raw=False
    )
    assert "dapi" not in rbs2 and "dapi" in fails2
    monkeypatch.setattr(sync_data, "_records_hash", orig_hash)


def test_unreadable_existing_database_refuses_sync(tmp_path, monkeypatch, caplog):
    db = tmp_path / "digidex.sqlite"
    db.write_bytes(b"not a sqlite database" * 4)
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    before = db.read_bytes()
    with caplog.at_level(logging.ERROR):
        rc = sync_data.run(["--sources", "dapi"], loader=_loader(_recs()),
                           reports_dir=tmp_path / "reports")
    assert rc == 1
    assert db.read_bytes() == before
    assert "cannot read existing database" in caplog.text
    assert not (tmp_path / "digidex.candidate.sqlite").exists()


def test_backfill_manifest_rejects_db_run_mismatch(published, tmp_path, monkeypatch):
    db, reports = published
    mpath = manifest_path_for(db)
    mpath.unlink()
    state = SyncState(tmp_path / ".sync_state.json")
    state.set("sync_data", sources=["dapi"], run_id="different-run", snapshot_date="2026-08-15")
    assert sync_data._backfill_manifest(db, state, reports, ["dapi"]) is False
    assert not mpath.exists()


def test_recovery_evidence_checks_sources_and_snapshot(published):
    db, reports = published
    state = SyncState(db.parent / ".sync_state.json")
    assert sync_data._verify_recovery_evidence(db, state, reports) is True
    mpath = manifest_path_for(db)
    m = read_manifest(mpath)
    # wrong manifest sources
    bad = {**m, "sources": ["official"]}
    write_manifest(bad, mpath)
    assert sync_data._verify_recovery_evidence(db, state, reports) is False
    # wrong manifest snapshot date
    bad2 = {**m, "snapshot_date": "1999-01-01"}
    write_manifest(bad2, mpath)
    assert sync_data._verify_recovery_evidence(db, state, reports) is False
    write_manifest(m, mpath)
    # wrong state snapshot date
    state.set("sync_data", sources=["dapi"], run_id=m["run_id"], snapshot_date="1999-01-01")
    assert sync_data._verify_recovery_evidence(db, state, reports) is False


def test_publish_reports_missing_or_corrupt_staging_raises_and_preserves_old(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    old_json = reports / "data-quality.json"
    old_json.write_text('{"old": true}', encoding="utf-8")
    staging = reports / ".staging"
    with pytest.raises(sync_data.ReportPublishError):
        sync_data._publish_reports(staging, reports, "abc")
    assert old_json.read_text("utf-8") == '{"old": true}'
    staging.mkdir()
    (staging / "data-quality.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(sync_data.ReportPublishError):
        sync_data._publish_reports(staging, reports, "abc")
    assert old_json.read_text("utf-8") == '{"old": true}'
    assert (staging / "data-quality.json").exists()


def test_skip_validation_checkpoint_failure_preserves_wal_and_returns_nonzero(published, tmp_path, monkeypatch):
    db, reports = published
    before = db.read_bytes()
    cleanup_called = []
    def failing_checkpoint(conn):
        try:
            conn.close()
        except sqlite3.Error:
            pass
        return False
    monkeypatch.setattr(sync_data, "checkpoint_and_close", failing_checkpoint)
    monkeypatch.setattr(sync_data, "cleanup_sidecars", lambda p: cleanup_called.append(p))
    rc = _run_sync(reports, _recs("v2"), extra=["--skip-validation"])
    assert rc == 1
    assert db.read_bytes() == before
    candidate = tmp_path / "digidex.candidate.sqlite"
    assert candidate.exists()
    assert cleanup_called == []  # checkpoint failure must not delete candidate sidecars


def test_partial_checkpoint_failure_preserves_candidate_and_returns_nonzero(published, tmp_path, monkeypatch):
    db, reports = published
    state_path = tmp_path / ".sync_state.json"
    state_path.write_text(json.dumps({"sync_data": {"sources": ["dapi", "official"]}}), encoding="utf-8")
    before = db.read_bytes()
    def failing_checkpoint(conn):
        try:
            conn.close()
        except sqlite3.Error:
            pass
        return False
    monkeypatch.setattr(sync_data, "checkpoint_and_close", failing_checkpoint)
    rc = sync_data.run(["--sources", "dapi", "--partial-ok"],
                       loader=_loader(_recs("v2")), reports_dir=reports)
    assert rc == 1
    assert db.read_bytes() == before


def test_image_stage_failure_invalidates_manifest_hashes(published, tmp_path, monkeypatch):
    import scripts.download_images as dl
    db, reports = published
    monkeypatch.setattr(dl, "download_all", lambda *a, **k: (0, 0, 0))
    monkeypatch.setattr(dl, "backfill_metadata", lambda *a, **k: 0)
    monkeypatch.setattr(dl, "ensure_thumbnails", lambda *a, **k: (1, 1))
    rc = _run_sync(reports, _recs("v2"), extra=["--images"])
    assert rc == 1
    m = read_manifest(manifest_path_for(db))
    assert m["image_stage"] == "failed"
    # checkpoint/restamp succeeded, so hashes stay valid even though thumbnails failed
    assert m["database_sha256"] is not None
    assert m["report_sha256"] is not None


def test_image_stage_report_missing_invalidates_manifest(published, tmp_path, monkeypatch):
    import scripts.download_images as dl
    db, reports = published
    monkeypatch.setattr(dl, "download_all", lambda *a, **k: (0, 0, 0))
    monkeypatch.setattr(dl, "backfill_metadata", lambda *a, **k: 0)
    monkeypatch.setattr(dl, "ensure_thumbnails", lambda *a, **k: (0, 0))
    monkeypatch.setattr(sync_data, "_restamp_report_db_sha", lambda *a, **k: (_ for _ in ()).throw(OSError("missing report")))
    rc = _run_sync(reports, _recs("v2"), extra=["--images"])
    assert rc == 1
    m = read_manifest(manifest_path_for(db))
    assert m["image_stage"] == "failed"
    assert m["database_sha256"] is None and m["report_sha256"] is None


def test_publish_cleanup_exception_reported_but_publish_succeeds(published, tmp_path, monkeypatch, caplog):
    db, reports = published
    real_cleanup = sync_data.cleanup_db_files
    calls = {"n": 0}
    def cleanup_boom(path):
        calls["n"] += 1
        if calls["n"] == 2:  # post-replace cleanup inside _publish
            raise OSError("simulated cleanup failure after replace")
        return real_cleanup(path)
    monkeypatch.setattr(sync_data, "cleanup_db_files", cleanup_boom)
    with caplog.at_level(logging.ERROR):
        rc = _run_sync(reports, _recs("v2"))
    assert rc == 0
    assert "cleanup failed" in caplog.text or "could not clean candidate" in caplog.text
    m = read_manifest(manifest_path_for(db))
    assert m["state_committed"] is True


def test_fetcher_close_exception_isolated_after_publish(tmp_path, monkeypatch, caplog):
    db = tmp_path / "digidex.sqlite"
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    reports = tmp_path / "reports"

    class BadFetcher:
        def close(self):
            raise OSError("simulated fetcher close failure")

    monkeypatch.setattr(sync_data, "make_fetcher", lambda **kw: BadFetcher())
    with caplog.at_level(logging.ERROR):
        rc = sync_data.run(["--sources", "dapi"], loader=_loader(_recs("v1")), reports_dir=reports)
    assert rc == 0
    assert "could not close HTTP fetcher" in caplog.text
    assert db.exists()
    assert not (tmp_path / "digidex.candidate.sqlite").exists()
    conn = connect_readonly(db, immutable=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 2
    finally:
        conn.close()
