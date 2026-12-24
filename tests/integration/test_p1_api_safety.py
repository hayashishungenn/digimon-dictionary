"""P1 API write-connection, offset/filter validation and error mapping tests."""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from apps.api import main as api_main
from tests.conftest import build_fixture_db


@pytest.fixture
def review_db(tmp_path):
    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.execute(
        "INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail) "
        "VALUES('digimon', NULL, 'ambiguous exact name needs review', '{}')"
    )
    conn.commit()
    conn.close()
    return db


def _client(db, monkeypatch, *, env="development"):
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    if env is None:
        monkeypatch.delenv("DIGIDEX_ENV", raising=False)
    else:
        monkeypatch.setenv("DIGIDEX_ENV", env)
    monkeypatch.delenv("DIGIDEX_ALLOW_REVIEW_WRITES", raising=False)
    return TestClient(api_main.app)


def test_zero_byte_db_is_not_ready_and_writes_never_create_or_modify(tmp_path, monkeypatch):
    zero = tmp_path / "zero.sqlite"
    zero.write_bytes(b"")
    with _client(zero, monkeypatch) as c:
        h = c.get("/api/health")
        assert h.status_code == 200 and h.json()["db_ready"] is False
        assert c.get("/api/meta").status_code == 503
        assert c.get("/api/digimon").status_code == 503
        r = c.post("/api/review/1/resolve", json={"status": "wontfix", "note": "x"})
        assert r.status_code == 503
    assert zero.read_bytes() == b""
    assert not list(tmp_path.glob("zero.sqlite-*"))


def test_missing_db_write_returns_503_and_creates_no_file(tmp_path, monkeypatch):
    missing = tmp_path / "absent.sqlite"
    with _client(missing, monkeypatch) as c:
        assert c.get("/api/health").json()["db_ready"] is False
        assert c.get("/api/meta").status_code == 503
        r = c.post("/api/review/1/resolve", json={"status": "wontfix", "note": "x"})
        assert r.status_code == 503
    assert not missing.exists()
    assert not list(tmp_path.glob("absent.sqlite*"))


def test_corrupt_db_file_returns_503_without_modification(tmp_path, monkeypatch):
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"this is definitely not a sqlite database file!!")
    before = bad.read_bytes()
    with _client(bad, monkeypatch) as c:
        assert c.get("/api/health").json()["db_ready"] is False
        # read on a non-empty corrupt file keeps the stable JSON 500 contract
        r_meta = c.get("/api/meta")
        assert r_meta.status_code == 500
        assert r_meta.json() == {"detail": "database query failed"}
        # writes use the stricter identity gate and refuse with 503
        assert c.post("/api/review/1/resolve", json={"status": "wontfix", "note": "x"}).status_code == 503
    assert bad.read_bytes() == before


def test_open_write_mode_rw_never_creates_missing_file(tmp_path, monkeypatch):
    missing = tmp_path / "race.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        api_main._open_write(missing)
    assert not missing.exists()
    # write endpoint on a vanished path also refuses without creating it
    monkeypatch.setenv("DIGIDEX_DB", str(missing))
    with pytest.raises(api_main.HTTPException) as excinfo:
        api_main._db_write()
    assert excinfo.value.status_code == 503
    assert not missing.exists()


def test_offset_limits_and_filter_validation(review_db, monkeypatch):
    with _client(review_db, monkeypatch) as c:
        assert c.get("/api/search", params={"q": "a", "offset": 1_000_001}).status_code == 422
        assert c.get("/api/review", params={"offset": 1_000_001}).status_code == 422
        assert c.get("/api/digimon", params={"offset": 1_000_001}).status_code == 422
        assert c.get("/api/digimon", params={"offset": 10**25}).status_code == 422
        assert c.get("/api/digimon", params={"limit": 10**25}).status_code == 422
        # invalid enum filters are rejected explicitly (not silently empty)
        assert c.get("/api/digimon", params={"level": "BOGUS"}).status_code == 422
        assert c.get("/api/digimon", params={"attribute": "bogus"}).status_code == 422
        assert c.get("/api/search", params={"q": "a", "level": "bogus"}).status_code == 422
        assert c.get("/api/search", params={"q": "a", "attribute": "bogus"}).status_code == 422
        # valid values remain accepted and paginate deterministically
        ok = c.get("/api/digimon", params={"level": "child", "attribute": "vaccine", "limit": 2, "offset": 0})
        assert ok.status_code == 200
        ok2 = c.get("/api/search", params={"q": "a", "level": "child", "offset": 0, "limit": 2})
        assert ok2.status_code == 200


def test_review_write_maps_locked_and_io_errors(review_db, monkeypatch):
    with _client(review_db, monkeypatch) as c:
        item_id = c.get("/api/review").json()["items"][0]["id"]

        def locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(api_main.queries, "resolve_review_item", locked)
        r = c.post(f"/api/review/{item_id}/resolve", json={"status": "wontfix", "note": "x"})
        assert r.status_code == 409

        def io_error(*a, **k):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(api_main.queries, "resolve_review_item", io_error)
        r2 = c.post(f"/api/review/{item_id}/resolve", json={"status": "wontfix", "note": "x"})
        assert r2.status_code == 503
        # item is still open
        conn = sqlite3.connect(review_db)
        status = conn.execute("SELECT status FROM manual_review_queue WHERE id=?", [item_id]).fetchone()[0]
        conn.close()
        assert status == "open"
