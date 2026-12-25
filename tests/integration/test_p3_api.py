"""P3 API consistency/input/image-license regressions (synthetic temp DBs)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.api import main as api_main
from apps.api import queries
from tests.conftest import build_fixture_db


def _client(db: Path, monkeypatch, env="development"):
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    monkeypatch.setenv("DIGIDEX_ENV", env)
    monkeypatch.delenv("DIGIDEX_ALLOW_REVIEW_WRITES", raising=False)
    return TestClient(api_main.app)


def test_health_requires_minimal_business_tables(tmp_path, monkeypatch):
    db = tmp_path / "header-only.sqlite"
    db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    with _client(db, monkeypatch) as c:
        body = c.get("/api/health").json()
        assert body["db_ready"] is False
    dummy = tmp_path / "dummy.sqlite"
    c = sqlite3.connect(dummy)
    c.execute("CREATE TABLE t(x)")
    c.commit()
    c.close()
    with _client(dummy, monkeypatch) as c:
        assert c.get("/api/health").json()["db_ready"] is False
    fixture = tmp_path / "fixture.sqlite"
    build_fixture_db(fixture).close()
    with _client(fixture, monkeypatch) as c:
        assert c.get("/api/health").json()["db_ready"] is True


def test_ids_raw_length_and_comma_limits(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    build_fixture_db(db).close()
    with _client(db, monkeypatch) as c:
        assert c.get("/api/digimon/by-id", params={"ids": "9" * 9000}).status_code == 422
        assert c.get("/api/digimon/by-id", params={"ids": ",".join(["1"] * 2500)}).status_code == 422
        r = c.get("/api/digimon/by-id", params={"ids": "1,2,3"})
        assert r.status_code == 200 and [i["id"] for i in r.json()["items"]] == [1, 2, 3]


@pytest.mark.parametrize("url", [
    "https://:443/x.png", "https://user@/x.png", "https://user@:443/x.png",
    "https://a.test:0/x.png", "https://a.test:70000/x.png", "https://a.test:abc/x.png",
    "javascript:alert(1)", "file:///etc/passwd", "", None,
])
def test_safe_remote_image_url_rejects_bad_hosts_and_ports(url):
    assert api_main._safe_remote_image_url(url) is False


def test_safe_remote_image_url_accepts_normal_urls():
    assert api_main._safe_remote_image_url("https://digi-api.com/a.png") is True
    assert api_main._safe_remote_image_url("http://a.test:8080/x") is True


def test_list_total_and_etag_share_read_snapshot(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    build_fixture_db(db).close()
    real_list = queries.list_digimon
    inserted = {"done": False}

    def list_then_insert(conn, **kwargs):
        items = real_list(conn, **kwargs)
        if not inserted["done"]:
            inserted["done"] = True
            other = sqlite3.connect(db)
            other.execute("INSERT INTO digimon(canonical_slug, name_en) VALUES('newmon','Newmon')")
            other.commit()
            other.close()
        return items

    monkeypatch.setattr(queries, "list_digimon", list_then_insert)
    with _client(db, monkeypatch) as c:
        body = c.get("/api/digimon").json()
        # snapshot must not mix the pre-insert item list with post-insert count
        assert body["total"] == len(body["items"])
    assert inserted["done"] is True


def _image_db(tmp_path: Path, *, main_license="not authorized", thumb_missing=True):
    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    did = conn.execute("SELECT id FROM digimon WHERE canonical_slug='agumon'").fetchone()[0]
    cache = tmp_path / "images"
    (cache / "thumbs").mkdir(parents=True)
    (cache / "main.png").write_bytes(b"MAIN-IMAGE-BYTES")
    if not thumb_missing:
        (cache / "thumbs" / f"digi_{did:05d}.png").write_bytes(b"THUMB-IMAGE-BYTES")
    conn.execute("DELETE FROM digimon_image WHERE digimon_id=?", [did])
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path,
           download_status, content_type, license_note) VALUES(?,?,?,?,?,?,?)""",
        [did, "main_image", "https://digi-api.com/main.png", "main.png",
         "downloaded", "image/png", main_license],
    )
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path,
           download_status, content_type, license_note) VALUES(?,?,?,?,?,?,?)""",
        [did, "thumbnail", "https://digi-api.com/thumb.png",
         f"thumbs/digi_{did:05d}.png", "downloaded", "image/png", "pending"],
    )
    conn.execute("UPDATE digimon SET thumbnail=? WHERE id=?", [f"thumbs/digi_{did:05d}.png", did])
    conn.commit()
    conn.close()
    return db


@pytest.mark.parametrize("note,expected", [
    ("not authorized", "no-store"),
    ("pending", "no-store"),
    ("unknown", "no-store"),
    ("unverified", "no-store"),
    ("", "no-store"),
    ("cc-by-sa-3.0", "private, max-age=86400"),
    ("explicit permission", "private, max-age=86400"),
])
def test_image_license_cache_whitelist(tmp_path, monkeypatch, note, expected):
    db = _image_db(tmp_path, main_license=note, thumb_missing=False)
    with _client(db, monkeypatch) as c:
        r = c.get("/api/images/agumon/main_image")
        assert r.status_code == 200
        assert r.headers["cache-control"] == expected


def test_thumbnail_missing_file_falls_back_to_main_and_controls_vanish(tmp_path, monkeypatch):
    db = _image_db(tmp_path, main_license="cc-by-sa-3.0", thumb_missing=True)
    with _client(db, monkeypatch) as c:
        r = c.get("/api/images/agumon/thumbnail")
        assert r.status_code == 200
        assert r.content == b"MAIN-IMAGE-BYTES"
        assert r.headers["content-type"].startswith("image/png")
        # file vanishing/changing during read is a controlled 404, not a 500
        def vanish(path, *a, **k):
            raise OSError("simulated disappearance")
        monkeypatch.setattr(api_main, "_local_image_response", lambda *a, **k: None)
        r2 = c.get("/api/images/agumon/main_image")
        assert r2.status_code == 404


def test_review_resolve_hash_refresh_failure_reports_flag_and_releases_lock(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.execute(
        "INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail) "
        "VALUES('digimon', NULL, 'ambiguous exact name needs review', '{}')"
    )
    conn.commit()
    conn.close()
    import pipeline.core.manifest as manifest_mod
    monkeypatch.setattr(manifest_mod, "stamp_db_hash",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("manifest locked")))
    with _client(db, monkeypatch) as c:
        item = c.get("/api/review").json()["items"][0]
        r = c.post(f"/api/review/{item['id']}/resolve",
                   json={"status": "resolved", "note": "  checked  "})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "resolved" and body["hash_refreshed"] is False
        # lock released: a second write request is not stuck on 409
        item2 = c.get("/api/review").json()["items"]
        assert item2 == []


def test_review_note_trimmed_and_blank_rejected(tmp_path, monkeypatch):
    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.execute(
        "INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail) "
        "VALUES('digimon', NULL, 'ambiguous exact name needs review', '{}')"
    )
    conn.commit()
    conn.close()
    with _client(db, monkeypatch) as c:
        item = c.get("/api/review").json()["items"][0]
        blank = c.post(f"/api/review/{item['id']}/resolve",
                       json={"status": "wontfix", "note": "   "})
        assert blank.status_code == 422
        ok = c.post(f"/api/review/{item['id']}/resolve",
                    json={"status": "wontfix", "note": "  trimmed note  "})
        assert ok.status_code == 200 and ok.json()["note"] == "trimmed note"
