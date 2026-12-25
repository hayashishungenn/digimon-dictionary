"""S1-1 integration tests: manual review workflow (API + CLI + migration).

Builds a fixture DB with a representative review queue (external_target /
matching_failure / conflict / wikitext / other), then exercises the API
list/filter/stats/export/resolve surfaces and the review_queue CLI. Also
verifies the v7 -> v8 migration adds note + run_id without losing rows.
"""
from __future__ import annotations

import csv

import pytest

from apps.api import queries
from pipeline.core.schema import connect
from tests.conftest import build_fixture_db


def _review_items(conn) -> None:
    """Insert one representative item per category (as the pipeline would)."""
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id)
           VALUES('edge', NULL, 'unresolved evolution target(s) for agumon',
                  '{"canonical_slug":"agumon","unresolved":[{"source":"wikimon","source_id":"X","ref":"[[FooMon]]"}]}',
                  'run-a')"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id)
           VALUES('relation', NULL, 'unresolved relation target(s) for gabumon',
                  '{"canonical_slug":"gabumon","unresolved":[{"source":"dapi","ref":"BarMon"}]}', 'run-a')"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id)
           VALUES('digimon', NULL, 'ambiguous exact name needs review',
                  '{"canonical_slug":"agumon-2006","record_sources":["dapi","wikimon"]}', 'run-a')"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id)
           VALUES('digimon', NULL, 'level conflict cannot be resolved by source priority',
                  '{"field":"level","candidates":[{"value":"adult","source":"dapi"},{"value":"perfect","source":"wikimon"}]}',
                  'run-a')"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id)
           VALUES('digimon', NULL, 'name_origin contains unresolved wikitext (P1-2)',
                  '{"canonical_slug":"agumon","field":"name_origin","value":"{{ETY|Foo}} [[bar]]"}', 'run-a')"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id)
           VALUES('game', NULL, 'unmatched Cyber Sleuth record',
                  '{"name":"SomeMon","digidb_id":999}', 'run-a')"""
    )
    conn.commit()


@pytest.fixture
def review_db(tmp_path):
    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    _review_items(conn)
    conn.close()
    return db


@pytest.fixture
def env_db(monkeypatch, review_db):
    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    return review_db


@pytest.fixture
def api_client(review_db, monkeypatch):
    """Context-managed TestClient for the synthetic local fixture.

    DIGIDEX_DB/DIGIDEX_ENV are set through monkeypatch (restored on teardown),
    never by mutating os.environ globally, and TestClient runs its lifespan via
    the `with` block. DIGIDEX_ENV=development models the explicit local-dev
    configuration needed for the review write endpoint (default-deny tests
    below override it).
    """
    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    monkeypatch.setenv("DIGIDEX_ENV", "development")
    from fastapi.testclient import TestClient

    from apps.api.main import app

    with TestClient(app) as client:
        yield client


# ---------------------------------------------------------------------------
# query layer: categories / filters / stats / resolve
# ---------------------------------------------------------------------------
def test_review_categories_are_derived(review_db):
    conn = connect(review_db)
    items = queries.list_review_items(conn)
    conn.close()
    by_id = {i["reason"]: i["category"] for i in items}
    assert by_id["unresolved evolution target(s) for agumon"] == "external_target"
    assert by_id["unresolved relation target(s) for gabumon"] == "external_target"
    assert by_id["ambiguous exact name needs review"] == "matching_failure"
    assert by_id["level conflict cannot be resolved by source priority"] == "conflict"
    assert by_id["name_origin contains unresolved wikitext (P1-2)"] == "wikitext"
    assert by_id["unmatched Cyber Sleuth record"] == "other"
    # detail is decoded JSON, run_id is present
    edge = next(i for i in items if i["category"] == "external_target" and i["entity_type"] == "edge")
    assert edge["detail"]["unresolved"][0]["source"] == "wikimon"
    assert edge["run_id"] == "run-a"


def test_review_filters(review_db):
    conn = connect(review_db)
    assert len(queries.list_review_items(conn, entity_type="edge")) == 1
    assert len(queries.list_review_items(conn, category="external_target")) == 2
    assert len(queries.list_review_items(conn, q="wikitext")) == 1
    assert queries.count_review_items(conn, category="conflict") == 1
    assert queries.count_review_items(conn, q="FooMon") == 1  # detail search
    conn.close()


def test_review_stats(review_db):
    conn = connect(review_db)
    stats = queries.review_stats(conn)
    conn.close()
    assert stats["open"] == 6
    assert stats["by_category"]["external_target"] == 2
    assert stats["by_category"]["matching_failure"] == 1
    assert stats["by_entity"]["digimon"] == 3


def test_resolve_requires_note_and_keeps_candidates(review_db):
    conn = connect(review_db)
    open_item = queries.list_review_items(conn, category="wikitext")[0]
    with pytest.raises(ValueError, match="note"):
        queries.resolve_review_item(conn, open_item["id"], status="wontfix", note="  ")
    with pytest.raises(ValueError, match="status"):
        queries.resolve_review_item(conn, open_item["id"], status="bogus", note="x")

    row = queries.resolve_review_item(conn, open_item["id"], status="wontfix", note="won't chase for now")
    assert row["status"] == "wontfix"
    assert row["note"] == "won't chase for now"
    assert row["resolved_at"] is not None
    # original candidates preserved verbatim
    after = queries.list_review_items(conn, status="wontfix")
    assert len(after) == 1
    assert after[0]["detail"]["value"] == "{{ETY|Foo}} [[bar]]"
    # already closed -> cannot re-resolve
    assert queries.resolve_review_item(conn, open_item["id"], status="resolved", note="x") is None
    conn.close()


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def test_api_review_list_and_filters(api_client):
    c = api_client
    body = c.get("/api/review").json()
    assert body["total"] == 6
    assert all(i["status"] == "open" for i in body["items"])
    assert {i["category"] for i in body["items"]} == {
        "external_target", "matching_failure", "conflict", "wikitext", "other",
    }
    ext = c.get("/api/review", params={"category": "external_target"}).json()
    assert ext["total"] == 2
    bad = c.get("/api/review", params={"status": "nope"})
    assert bad.status_code == 422
    stats = c.get("/api/review/stats").json()
    assert stats["open"] == 6


def test_api_review_resolve(api_client):
    c = api_client
    item = c.get("/api/review", params={"category": "matching_failure"}).json()["items"][0]
    r = c.post(f"/api/review/{item['id']}/resolve",
               json={"status": "resolved", "note": "confirmed the 2006 variant"})
    assert r.status_code == 200
    assert r.json()["status"] == "resolved"
    # empty note refused
    r2 = c.post(f"/api/review/{item['id']}/resolve",
                json={"status": "wontfix", "note": ""})
    assert r2.status_code == 422
    # unknown id 404
    assert c.post("/api/review/999999/resolve",
                  json={"status": "wontfix", "note": "x"}).status_code == 404


def test_api_review_export_json_and_csv(api_client):
    c = api_client
    j = c.get("/api/review/export", params={"format": "json"}).json()
    assert j["count"] == 6
    assert j["items"][0]["detail"]  # decoded detail included
    csv_resp = c.get("/api/review/export", params={"format": "csv"})
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(csv_resp.text.splitlines()))
    assert rows[0][0] == "id"
    assert rows[0][3] == "category"
    assert len(rows) == 7  # header + 6 items
    matching = c.get(
        "/api/review/export",
        params={"format": "json", "category": "matching_failure"},
    ).json()
    assert matching["count"] == 1
    assert matching["items"][0]["category"] == "matching_failure"


def test_api_review_pagination_and_category_filter_in_sql(api_client):
    """P2-03: list pagination and category filtering happen in SQL — limit/offset
    work, total stays accurate, and a category filter composes with pagination."""
    c = api_client
    body = c.get("/api/review", params={"limit": 2, "offset": 2}).json()
    assert len(body["items"]) == 2
    assert body["total"] == 6
    ids = [i["id"] for i in body["items"]]
    # offset 0 -> ids 1..2, offset 2 -> ids 3..4 (ORDER BY id)
    assert ids[0] > 2
    # category filter + limit/offset
    ext = c.get("/api/review", params={"category": "external_target", "limit": 1, "offset": 1}).json()
    assert len(ext["items"]) == 1
    assert ext["items"][0]["category"] == "external_target"
    assert ext["total"] == 2
    # count reflects the category filter (SQL COUNT)
    stats = c.get("/api/review/stats").json()
    assert stats["by_category"]["external_target"] == 2


def test_api_review_export_overflow_refused(api_client, monkeypatch):
    """P2-03: an export that would exceed the cap must be refused (413), never
    silently truncated."""
    from apps.api import queries as q

    # P3: export uses one EXPORT_CAP+1 query (no separate count query)
    def overflow_items(*a, **k):
        assert k.get("limit") == 10_001
        return [{}] * 10_001

    monkeypatch.setattr(q, "list_review_items", overflow_items)
    monkeypatch.setattr(
        q, "count_review_items",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("export must not pre-count")),
    )
    c = api_client
    r = c.get("/api/review/export", params={"format": "json"})
    assert r.status_code == 413
    r2 = c.get("/api/review/export", params={"format": "csv"})
    assert r2.status_code == 413


def test_review_writes_serialized_with_sync_lock(review_db, api_client, monkeypatch):
    """P1-01: API and CLI review writes must not proceed while a sync holds the
    DB lock — they return 409 / non-zero instead of racing the publish."""
    import scripts.review_queue as rq
    from pipeline.core.lock import SyncLock, db_lock_path

    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    c = api_client
    item = c.get("/api/review").json()["items"][0]

    with SyncLock(db_lock_path(review_db)):
        # API resolve refused (409), item unchanged
        r = c.post(f"/api/review/{item['id']}/resolve",
                   json={"status": "wontfix", "note": "racing"})
        assert r.status_code == 409
        # CLI resolve refused (non-zero)
        assert rq.main(["resolve", str(item["id"]), "--status", "wontfix", "--note", "racing"]) == 1
        conn = connect(review_db)
        status = conn.execute(
            "SELECT status FROM manual_review_queue WHERE id=?", [item["id"]]
        ).fetchone()["status"]
        conn.close()
        assert status == "open"  # nothing changed while the lock was held

    # once the lock is free the same write succeeds
    assert c.post(f"/api/review/{item['id']}/resolve",
                  json={"status": "wontfix", "note": "after sync"}).status_code == 200


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def test_cli_stats_list_show_resolve_export(review_db, monkeypatch, tmp_path):
    import scripts.review_queue as rq

    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    assert rq.main(["stats"]) == 0
    assert rq.main(["list", "--category", "wikitext"]) == 0
    assert rq.main(["show", "5"]) == 0  # wikitext item
    # resolve via CLI
    assert rq.main(["resolve", "5", "--status", "resolved", "--note", "checked the original"]) == 0
    conn = connect(review_db)
    row = conn.execute("SELECT status, note FROM manual_review_queue WHERE id=5").fetchone()
    conn.close()
    assert row["status"] == "resolved" and "checked" in row["note"]
    # export csv
    out = tmp_path / "queue.csv"
    assert rq.main(["export", "--status", "resolved", "--format", "csv", "--out", str(out)]) == 0
    assert out.exists()
    data = out.read_text("utf-8")
    assert "category" in data and "resolved" in data


def test_cli_bad_resolve_returns_nonzero(review_db, monkeypatch):
    import scripts.review_queue as rq

    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    assert rq.main(["resolve", "999999", "--status", "resolved", "--note", "x"]) == 1


def test_review_history_preserves_note_across_rebuild(tmp_path):
    """A resolved item's explanation note must survive a candidate rebuild
    (S1-1: '状态变更可重复读取且不丢失')."""
    import scripts.sync_data as sd
    from pipeline.core.schema import create_schema

    live = tmp_path / "live.sqlite"
    conn = build_fixture_db(live)
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, reason, status, note, resolved_at, run_id)
           VALUES('digimon','ambiguous name','wontfix','won''t chase — dub-only','2026-08-15T00:00:00+00:00','run-a')"""
    )
    conn.commit()
    conn.close()

    candidate = tmp_path / "candidate.sqlite"
    cconn = connect(candidate)
    create_schema(cconn)
    sd._preserve_review_history(live, cconn)
    row = cconn.execute("SELECT status, note, run_id FROM manual_review_queue").fetchone()
    cconn.close()
    assert row is not None
    assert row["status"] == "wontfix"
    assert row["note"] == "won't chase — dub-only"
    assert row["run_id"] == "run-a"


# ---------------------------------------------------------------------------
# migration: v7 -> v8 keeps rows and adds note/run_id
# ---------------------------------------------------------------------------
def test_migration_adds_note_and_run_id(tmp_path):
    from pipeline.core.schema import SCHEMA_VERSION as SV
    from pipeline.core.schema import create_schema

    db = tmp_path / "old.sqlite"
    conn = connect(db)
    # build a v7-schema DB by hand: apply the base DDL then set user_version=7
    create_schema(conn)
    conn.execute("PRAGMA user_version = 7")
    # simulate the v7 review table (no note/run_id) by recreating it
    conn.execute("DROP TABLE manual_review_queue")
    conn.execute(
        """CREATE TABLE manual_review_queue (
            id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER,
            reason TEXT NOT NULL, detail TEXT, status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT (datetime('now')), resolved_at TEXT)"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, reason) VALUES('edge', 'unresolved target')"""
    )
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    # reopening runs the v8 migration
    conn = connect(db)
    create_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SV
    cols = {r[1] for r in conn.execute("PRAGMA table_info(manual_review_queue)")}
    assert "note" in cols and "run_id" in cols
    row = conn.execute("SELECT reason FROM manual_review_queue").fetchone()
    assert row["reason"] == "unresolved target"  # data preserved
    conn.close()


# ---------------------------------------------------------------------------
# Helium P1: review write endpoint is default-deny (explicit local env or opt-in)
# ---------------------------------------------------------------------------
def _post_resolve(client, item_id: int, note: str = "checked"):
    return client.post(f"/api/review/{item_id}/resolve",
                       json={"status": "wontfix", "note": note})


@pytest.mark.parametrize("env_value", [None, "", "prod", "production ", " production ", "staging", "ProductionX"])
def test_review_writes_default_deny(review_db, monkeypatch, env_value):
    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    monkeypatch.delenv("DIGIDEX_ALLOW_REVIEW_WRITES", raising=False)
    if env_value is None:
        monkeypatch.delenv("DIGIDEX_ENV", raising=False)
    else:
        monkeypatch.setenv("DIGIDEX_ENV", env_value)
    from fastapi.testclient import TestClient

    from apps.api.main import app

    with TestClient(app) as c:
        item_id = c.get("/api/review").json()["items"][0]["id"]
        r = _post_resolve(c, item_id)
        assert r.status_code == 403, env_value
    conn = connect(review_db)
    status = conn.execute("SELECT status FROM manual_review_queue WHERE id=?", [item_id]).fetchone()[0]
    conn.close()
    assert status == "open"


@pytest.mark.parametrize("env_value", ["development", "dev", "local", "test", " DEVELOPMENT "])
def test_review_writes_allowed_for_explicit_local_env(review_db, monkeypatch, env_value):
    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    monkeypatch.setenv("DIGIDEX_ENV", env_value)
    monkeypatch.delenv("DIGIDEX_ALLOW_REVIEW_WRITES", raising=False)
    from fastapi.testclient import TestClient

    from apps.api.main import app

    with TestClient(app) as c:
        item_id = c.get("/api/review").json()["items"][0]["id"]
        assert _post_resolve(c, item_id).status_code == 200


@pytest.mark.parametrize("env_value", [None, "production", "production ", "unknown"])
def test_review_writes_explicit_opt_in_and_production_rules(review_db, monkeypatch, env_value):
    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    if env_value is None:
        monkeypatch.delenv("DIGIDEX_ENV", raising=False)
    else:
        monkeypatch.setenv("DIGIDEX_ENV", env_value)
    monkeypatch.delenv("DIGIDEX_ALLOW_REVIEW_WRITES", raising=False)
    from fastapi.testclient import TestClient

    from apps.api.main import app

    with TestClient(app) as c:
        item_id = c.get("/api/review").json()["items"][0]["id"]
        assert _post_resolve(c, item_id).status_code == 403
        # explicit opt-in (trimmed) opens the endpoint deliberately
        monkeypatch.setenv("DIGIDEX_ALLOW_REVIEW_WRITES", " True ")
        assert _post_resolve(c, item_id).status_code == 200


def test_cors_origins_trims_env(monkeypatch):
    from apps.api.main import _cors_origins

    monkeypatch.setenv("DIGIDEX_CORS_ORIGINS", "https://a.example")
    monkeypatch.setenv("DIGIDEX_ENV", " development ")
    assert _cors_origins() == ["https://a.example"]
    monkeypatch.setenv("DIGIDEX_CORS_ORIGINS", "https://a.example,*")
    assert "*" in _cors_origins()
    monkeypatch.setenv("DIGIDEX_ENV", "production ")
    assert "*" not in _cors_origins()


def test_export_csv_neutralises_formula_and_declares_utf8(review_db, api_client, monkeypatch):
    c = api_client
    item = c.get("/api/review", params={"category": "matching_failure"}).json()["items"][0]
    assert _post_resolve(c, item["id"], note="=HYPERLINK(\"http://evil\",\"x\")").status_code == 200
    r = c.get("/api/review/export", params={"format": "csv", "status": "wontfix"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    rows = list(csv.reader(r.text.splitlines()))
    notes = [row[-1] for row in rows[1:]]
    assert notes == ["'=HYPERLINK(\"http://evil\",\"x\")"]


def test_resolve_refreshes_manifest_and_report_hashes(review_db, api_client, monkeypatch):
    import hashlib
    import json

    from pipeline.core.manifest import (
        build_manifest,
        consistency_report,
        manifest_path_for,
        write_manifest,
    )
    from pipeline.core.schema import SCHEMA_VERSION

    report_path = review_db.parent / "reports" / "data-quality.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    db_sha = hashlib.sha256(review_db.read_bytes()).hexdigest()
    report_path.write_text(json.dumps({"db_sha256": db_sha}), "utf-8")
    report_sha = hashlib.sha256(report_path.read_bytes()).hexdigest()
    write_manifest(
        build_manifest(
            run_id="r1", snapshot_date="2026-12-24", sources=["dapi"],
            db_sha256=db_sha, report_sha256=report_sha, schema_version=SCHEMA_VERSION,
            image_stage="skipped", is_incremental_baseline=True, state_committed=True,
        ),
        manifest_path_for(review_db),
    )
    c = api_client
    item_id = c.get("/api/review").json()["items"][0]["id"]
    assert _post_resolve(c, item_id).status_code == 200
    cons = consistency_report(review_db)
    assert cons["database_sha256_matches_db"] is True
    assert cons["report_sha256_matches_report"] is True
    assert cons["report_db_sha256_matches_db"] is True


def test_review_category_sql_matches_python_for_edge_reasons(review_db):
    """The SQL CASE (list/count) and Python category (stats) must agree for
    every supported reason pattern, including 'not in the current' and
    'not matched'."""
    conn = connect(review_db)
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail)
           VALUES('digimon', NULL, 'slug target not in the current dataset', '{}')"""
    )
    conn.execute(
        """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail)
           VALUES('digimon', NULL, 'ref not matched to any entity', '{}')"""
    )
    conn.commit()
    stats = queries.review_stats(conn)
    for cat in ("external_target", "matching_failure", "conflict", "wikitext", "other"):
        assert stats["by_category"].get(cat, 0) == queries.count_review_items(conn, category=cat), cat
    assert queries.count_review_items(conn, category="external_target") == 3
    assert queries.count_review_items(conn, category="matching_failure") == 2
    conn.close()


def test_review_show_finds_item_beyond_default_list_limit(review_db, monkeypatch, capsys):
    import scripts.review_queue as rq

    conn = connect(review_db)
    conn.executemany(
        "INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail) VALUES('digimon', NULL, ?, '{}')",
        [[f"bulk review item {i}"] for i in range(230)],
    )
    conn.commit()
    last_id = conn.execute("SELECT MAX(id) FROM manual_review_queue").fetchone()[0]
    conn.close()
    monkeypatch.setenv("DIGIDEX_DB", str(review_db))
    assert rq.main(["show", str(last_id)]) == 0
    out = capsys.readouterr().out
    assert f'"id": {last_id}' in out
