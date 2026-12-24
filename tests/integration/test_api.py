"""API integration tests (FastAPI TestClient against a fixture DB)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(fixture_db):
    from apps.api.main import app

    path, _conn = fixture_db
    prev = os.environ.get("DIGIDEX_DB")
    os.environ["DIGIDEX_DB"] = str(path)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        if prev is None:
            os.environ.pop("DIGIDEX_DB", None)
        else:
            os.environ["DIGIDEX_DB"] = prev


def _ids(items):
    return [i["id"] for i in items]


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["db_ready"] is True


def test_meta(client):
    r = client.get("/api/meta")
    assert r.status_code == 200
    meta = r.json()
    assert meta["counts"]["total"] == 6
    assert meta["snapshot"]["official_count"] == 6
    levels = {lv["value"] for lv in meta["levels"]}
    assert "child" in levels and "ultimate" in levels


def test_list(client):
    r = client.get("/api/digimon")
    body = r.json()
    assert body["total"] == 6
    assert len(body["items"]) == 6


def test_list_filter_level(client):
    r = client.get("/api/digimon", params={"level": "adult"})
    body = r.json()
    assert body["total"] == 1
    assert body["items"][0]["canonical_slug"] == "greymon"


def test_list_filter_attribute(client):
    r = client.get("/api/digimon", params={"attribute": "vaccine"})
    assert r.json()["total"] == 6


def test_list_filter_group(client):
    r = client.get("/api/digimon", params={"group": "Royal Knights"})
    body = r.json()
    assert body["total"] == 1
    assert body["items"][0]["canonical_slug"] == "wargreymon"


def test_list_sort_recent(client):
    # regression: sort=recent used to produce invalid SQL (DESC ASC -> 500)
    r = client.get("/api/digimon", params={"sort": "recent", "order": "desc", "limit": 3})
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 3


def test_list_pagination(client):
    r1 = client.get("/api/digimon", params={"limit": 2, "offset": 0})
    r2 = client.get("/api/digimon", params={"limit": 2, "offset": 2})
    ids1 = [i["id"] for i in r1.json()["items"]]
    ids2 = [i["id"] for i in r2.json()["items"]]
    assert ids1 and ids2
    assert set(ids1).isdisjoint(ids2)  # pages do not overlap


def test_detail_by_slug(client):
    r = client.get("/api/digimon/agumon")
    assert r.status_code == 200
    d = r.json()
    assert d["names"]["zh_cn"] == "亚古兽"
    assert d["names"]["en"] == "Agumon"
    assert d["names"]["ja"] == "アグモン"
    assert d["level"] == "child"
    assert d["attribute"] == "vaccine"
    assert len(d["skills"]) == 2
    assert d["profile"]["en"] == "A Reptile Digimon."
    # evolution neighborhood
    assert d["evolution"]["center"] == d["id"]
    slugs = [n["canonical_slug"] for n in d["evolution"]["nodes"].values()]
    assert "koromon" in slugs and "greymon" in slugs


def test_detail_404(client):
    assert client.get("/api/digimon/does-not-exist").status_code == 404


def test_unicode_digit_ident_is_404_not_500(client):
    """str.isdigit() accepts Unicode digits (², ³, ¹, ٤) that int() then rejects
    with a 500 — every {ident} route must treat them as an unknown slug (404),
    never crash (the P2-04 ASCII-decimal rule applied to get_digimon)."""
    for p in ["²", "³", "¹", "٤"]:
        assert client.get(f"/api/digimon/{p}").status_code == 404
        assert client.get(f"/api/digimon/{p}/evolution").status_code == 404
        assert client.get(f"/api/digimon/{p}/skills").status_code == 404
        assert client.get(f"/api/digimon/{p}/aliases").status_code == 404
        assert client.get(f"/api/digimon/{p}/relations").status_code == 404
        assert client.get(f"/api/images/{p}/main_image").status_code == 404
    # plain ASCII decimal ids still resolve to a real digimon
    assert client.get("/api/digimon/1").status_code == 200


def test_by_ids_returns_requested_order(client, fixture_db):
    """The favorites endpoint returns list items in the requested id order,
    drops ids that don't exist, and is never shadowed by /digimon/{ident}."""
    _path, conn = fixture_db
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM digimon WHERE canonical_slug IN ('agumon','gabumon','wargreymon') ORDER BY id"
    )]
    # request in a non-id order to prove ordering follows the request
    ordered = [ids[2], ids[0], ids[1]]
    r = client.get("/api/digimon/by-id", params={"ids": ",".join(map(str, ordered))})
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["id"] for i in items] == ordered
    # nonexistent ids are dropped, not an error
    r2 = client.get("/api/digimon/by-id", params={"ids": "99999,1"})
    assert r2.status_code == 200
    assert [i["id"] for i in r2.json()["items"]] == [1]
    # "by-id" must not be captured by the /digimon/{ident} detail route
    assert client.get("/api/digimon/by-id").status_code == 422  # missing query param
    assert client.get("/api/digimon/by-id", params={"ids": "abc"}).json()["items"] == []


def test_by_ids_unicode_digits_are_ignored_not_500(client):
    """P2-04: tokens like '²' pass str.isdigit() but int() rejects them — the
    endpoint must ignore non-ASCII digits instead of returning a 500."""
    r = client.get("/api/digimon/by-id", params={"ids": "²"})
    assert r.status_code == 200
    assert r.json()["items"] == []
    # mixed input: valid ids kept, unicode/empty/negative tokens ignored
    r2 = client.get("/api/digimon/by-id", params={"ids": "1,²,2,,−3"})
    assert r2.status_code == 200
    assert [i["id"] for i in r2.json()["items"]] == [1, 2]


def test_queries_are_observable(client, caplog):
    """Every API request records SQL count + elapsed for the DB session (S1-3)."""
    import logging

    with caplog.at_level(logging.INFO, logger="apps.api.main"):
        assert client.get("/api/search", params={"q": "亚古兽"}).status_code == 200
        assert client.get("/api/digimon/agumon").status_code == 200
    sessions = [
        r.getMessage() for r in caplog.records
        if r.name == "apps.api.main" and "api db session" in r.getMessage()
    ]
    assert len(sessions) == 2
    for line in sessions:
        assert "SQL in" in line  # e.g. "api db session: 3 SQL in 1.2 ms"


def test_search_chinese(client):
    r = client.get("/api/search", params={"q": "亚古兽"})
    items = r.json()["items"]
    assert any(i["canonical_slug"] == "agumon" for i in items)


def test_search_traditional_chinese_converts(client):
    # §35: 简繁转换 — 繁体 "亞古獸" must hit the same 亚古兽 entity
    r = client.get("/api/search", params={"q": "亞古獸"})
    items = r.json()["items"]
    assert any(i["canonical_slug"] == "agumon" for i in items)


def test_search_fan_alias(client, fixture_db):
    # §35: fan abbreviation "战暴" resolves via fan_translation alias
    _path, conn = fixture_db
    by_slug = {r["canonical_slug"]: r["id"] for r in conn.execute("SELECT id, canonical_slug FROM digimon")}
    conn.execute(
        """INSERT OR IGNORE INTO digimon_alias
           (digimon_id, alias, language, alias_type, source, verified)
           VALUES(?,?,?,?,?,?)""",
        [by_slug["wargreymon"], "战暴", "zh_cn", "fan_translation", "manual", 0],
    )
    conn.commit()
    r = client.get("/api/search", params={"q": "战暴"})
    assert any(i["canonical_slug"] == "wargreymon" for i in r.json()["items"])


def test_search_japanese(client):
    r = client.get("/api/search", params={"q": "アグモン"})
    items = r.json()["items"]
    assert any(i["canonical_slug"] == "agumon" for i in items)


def test_search_english_partial(client):
    r = client.get("/api/search", params={"q": "Wargre"})
    items = r.json()["items"]
    assert any(i["canonical_slug"] == "wargreymon" for i in items)


def test_search_space_variant(client):
    # §35: "War Greymon" (with space) must hit the WarGreymon entity
    r = client.get("/api/search", params={"q": "War Greymon"})
    items = r.json()["items"]
    assert any(i["canonical_slug"] == "wargreymon" for i in items)


def test_search_returns_same_entity_across_languages(client):
    def find(q):
        return client.get("/api/search", params={"q": q}).json()["items"][0]["id"]

    zh = find("亚古兽")
    en = find("Agumon")
    ja = find("アグモン")
    assert zh == en == ja


def test_search_detail_lookup_is_batched(fixture_db):
    """P2-05: search must batch the detail lookup — the SQL count must not grow
    ~1 per extra result (a limit=100 search used to run 100 extra queries)."""
    from apps.api import queries

    _path, conn = fixture_db

    def count_for(limit):
        c = {"n": 0}
        conn.set_trace_callback(lambda _sql: c.__setitem__("n", c["n"] + 1))
        try:
            items = queries.search_digimon(conn, "a", limit=limit)
        finally:
            conn.set_trace_callback(None)
        return c["n"], len(items)

    n_small, k_small = count_for(1)
    n_large, k_large = count_for(6)
    assert k_small >= 1 and k_large >= k_small
    # the batched lookup is ONE query regardless of limit — widening the result
    # window must not add a query per extra row.
    assert n_large - n_small <= 2


def test_evolution_endpoint(client):
    r = client.get("/api/digimon/agumon/evolution", params={"depth": 2})
    assert r.status_code == 200
    g = r.json()
    assert g["center"] is not None
    assert len(g["edges"]) >= 2


def test_skills_endpoint(client):
    r = client.get("/api/digimon/agumon/skills")
    names = [s["name_en"] for s in r.json()]
    assert "Baby Flame" in names


def test_aliases_endpoint(client):
    r = client.get("/api/digimon/agumon/aliases")
    assert r.status_code == 200


def test_group_endpoint(client):
    r = client.get("/api/groups/Royal Knights")
    assert r.status_code == 200
    assert r.json()["count"] == 1


def test_relations_in_detail(client):
    d = client.get("/api/digimon/wargreymon").json()
    rel_types = {rel["relation_type"] for rel in d["relations"]}
    assert "same_species" in rel_types


def test_game_stats_in_detail(client, fixture_db):
    """game stats appear in detail but never touch world-view fields."""
    from pipeline.core.models import SourceDigimon, SourceName
    from pipeline.sources.digidb import import_game_stats

    _path, conn = fixture_db
    rec = SourceDigimon(
        source="digidb", source_id="1",
        names=[SourceName("Agumon", "en", status="community", source="digidb")],
        extra={"game": "Digimon Story: Cyber Sleuth", "game_short": "cyber-sleuth",
               "game_stats": {"hp": 1030, "sp": 200, "atk": 131, "def": 100, "int": 90,
                              "spd": 95, "memory": 5, "equip slots": 2, "stage": "Rookie",
                              "element": "Neutral"}},
    )
    import_game_stats(conn, [rec])

    d = client.get("/api/digimon/agumon").json()
    assert len(d["game_stats"]) == 1
    gs = d["game_stats"][0]
    assert gs["game"] == "Digimon Story: Cyber Sleuth"
    assert gs["hp"] == 1030
    # world-view level untouched (still child from the fixture)
    assert d["level"] == "child"


# ---------------------------------------------------------------------------
# T5: security + search + response contract
# ---------------------------------------------------------------------------
def test_health_does_not_leak_paths(client):
    """/api/health must not expose db_path or absolute filesystem info."""
    body = client.get("/api/health").json()
    assert "db_path" not in body
    assert "DIGIDEX_DB" not in body
    assert "C:" not in str(body)
    assert body["ok"] is True


def test_cors_defaults_to_localhost(monkeypatch):
    from apps.api.main import _cors_origins

    monkeypatch.delenv("DIGIDEX_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("DIGIDEX_ENV", raising=False)
    origins = _cors_origins()
    assert "*" not in origins
    assert "http://localhost:5173" in origins


def test_cors_env_override(monkeypatch):
    from apps.api.main import _cors_origins

    monkeypatch.setenv("DIGIDEX_CORS_ORIGINS", "https://a.example,https://b.example")
    assert _cors_origins() == ["https://a.example", "https://b.example"]


def test_cors_refuses_wildcard_outside_dev(monkeypatch):
    """A literal '*' is refused unless DIGIDEX_ENV=development."""
    from apps.api.main import _cors_origins

    monkeypatch.setenv("DIGIDEX_CORS_ORIGINS", "*")
    monkeypatch.delenv("DIGIDEX_ENV", raising=False)
    assert "*" not in _cors_origins()

    monkeypatch.setenv("DIGIDEX_ENV", "development")
    assert "*" in _cors_origins()


def test_search_like_wildcards_are_escaped(client):
    """A '%' or '_' in user input must not become a full-table wildcard."""
    r = client.get("/api/search", params={"q": "%"})
    assert r.status_code == 200
    assert r.json()["count"] == 0

    r = client.get("/api/search", params={"q": "_"})
    assert r.status_code == 200
    assert r.json()["count"] == 0

    r = client.get("/api/search", params={"q": "A%"})
    assert r.status_code == 200
    assert all("A%" not in (i["name_en"] or "") for i in r.json()["items"])


def test_search_malformed_fts_and_quotes_are_safe(client):
    # quotes make a malformed FTS phrase -> observable fallback, never a 500
    r = client.get("/api/search", params={"q": '"'})
    assert r.status_code == 200

    r = client.get("/api/search", params={"q": "not-a-digimon-zzz"})
    assert r.status_code == 200
    assert r.json()["count"] == 0


def test_search_pagination_contract(client):
    """P4 supersedes T5.4: keyword search carries offset/total/limit and
    pages are disjoint slices of one ranking; `count` stays the page size
    so pre-P4 clients keep working."""
    body = client.get("/api/search", params={"q": "Agumon"}).json()
    assert body["offset"] == 0 and body["limit"] == 30
    assert body["total"] >= body["count"] >= 1
    page1 = client.get("/api/search", params={"q": "a", "limit": 2, "offset": 0}).json()
    page2 = client.get("/api/search", params={"q": "a", "limit": 2, "offset": 2}).json()
    ids1 = {i["id"] for i in page1["items"]}
    ids2 = {i["id"] for i in page2["items"]}
    assert ids1 and ids2 and ids1.isdisjoint(ids2)
    assert page1["total"] == page2["total"]


def test_search_filter_superposition(client, fixture_db):
    """P4: search narrows by the list filters instead of discarding them —
    level=ultimate + q must return only ultimate hits, and a filter that
    excludes the keyword hit must not resurrect it on page 2."""
    r = client.get("/api/search", params={"q": "Grey", "level": "ultimate"})
    assert r.status_code == 200
    body = r.json()
    assert all(i["level"] == "ultimate" for i in body["items"])
    assert any(i["canonical_slug"] == "wargreymon" for i in body["items"])
    assert body["total"] == body["count"]

    r2 = client.get("/api/search", params={"q": "Agumon", "level": "ultimate"})
    assert r2.json()["total"] == 0


def test_relations_express_direction(client):
    """The fixture has wargreymon -> agumon (same_species). Both endpoints must
    state the direction explicitly while keeping to_id as the other digimon."""
    wg = client.get("/api/digimon/wargreymon").json()
    ag = client.get("/api/digimon/agumon").json()

    out = [r for r in wg["relations"] if r["relation_type"] == "same_species"]
    assert out and out[0]["direction"] == "out"
    assert out[0]["from_id"] == wg["id"]
    assert out[0]["to_id"] == ag["id"]
    assert out[0]["canonical_slug"] == "agumon"

    inc = [r for r in ag["relations"] if r["relation_type"] == "same_species"]
    assert inc and inc[0]["direction"] == "in"
    assert inc[0]["from_id"] == wg["id"]
    assert inc[0]["to_id"] == ag["id"]


def test_evolution_depth_and_bounds(client):
    # depth=0 rejected (ge=1)
    assert client.get("/api/digimon/agumon/evolution", params={"depth": 0}).status_code == 422
    # depth > 3 rejected (le=3, P0-1: no depth=4 explosion)
    assert client.get("/api/digimon/agumon/evolution", params={"depth": 4}).status_code == 422
    assert client.get("/api/digimon/agumon/evolution", params={"depth": 5}).status_code == 422
    # non-integer depth rejected
    assert client.get("/api/digimon/agumon/evolution", params={"depth": "x"}).status_code == 422
    # depth=2 returns a neighbourhood with edges; every edge node is present
    g = client.get("/api/digimon/agumon/evolution", params={"depth": 2}).json()
    assert g["center"] is not None
    assert len(g["edges"]) >= 1
    for e in g["edges"]:
        # JSON serializes dict keys to strings; the frontend indexes with String()
        assert str(e["from"]) in g["nodes"] and str(e["to"]) in g["nodes"]


def test_evolution_response_has_budget_metadata(client):
    """P0-1: the response exposes explicit depth/counts/truncation so the UI can
    tell the user when part of the graph was dropped."""
    g = client.get("/api/digimon/agumon/evolution", params={"depth": 1}).json()
    assert g["node_count"] == len(g["nodes"])
    assert g["edge_count"] == len(g["edges"])
    assert g["depth"] >= 1
    assert isinstance(g["truncated"], bool)
    assert isinstance(g["dropped_edges"], int)
    # center always present
    assert str(g["center"]) in g["nodes"]


def test_evolution_truncates_at_budget(client):
    """A pathological hub must not return an unbounded graph: when the node/edge
    budget is hit the server stops and marks the response truncated."""
    from apps.api.queries import EVOLUTION_EDGE_BUDGET, EVOLUTION_NODE_BUDGET

    g = client.get("/api/digimon/agumon/evolution", params={"depth": 3}).json()
    assert g["edge_count"] <= EVOLUTION_EDGE_BUDGET
    assert g["node_count"] <= EVOLUTION_NODE_BUDGET
    if g["truncated"]:
        assert g["dropped_edges"] > 0
        # every edge endpoint resolves to a node in the partial graph
        for e in g["edges"]:
            assert str(e["from"]) in g["nodes"] and str(e["to"]) in g["nodes"]


def test_evolution_unknown_slug_404(client):
    assert client.get("/api/digimon/does-not-exist/evolution", params={"depth": 1}).status_code == 404


def test_evolution_node_budget_holds_at_boundary(monkeypatch):
    """Regression for a reported boundary overflow ("can exceed 500 nodes").

    The cap is provably safe: the edge query is anchored on the current frontier
    (``from IN(frontier) OR to IN(frontier)``) and every frontier node is already
    in ``visited``, so a processed edge adds at most ONE new node — the
    ``len(node_ids) >= budget`` guard therefore cannot overshoot. An adversarial
    breadth-heavy tree still stops exactly at the budget.
    """
    import sqlite3

    import apps.api.queries as q

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE digimon (id INTEGER PRIMARY KEY, canonical_slug TEXT NOT NULL UNIQUE, "
        "name_zh_cn TEXT, name_en TEXT, name_ja TEXT, level TEXT, main_image TEXT)"
    )
    N = 200
    conn.executemany(
        "INSERT INTO digimon (id, canonical_slug, name_en) VALUES (?,?,?)",
        [(i, f"d{i}", f"D{i}") for i in range(N)],
    )
    conn.execute(
        "CREATE TABLE evolution_edge (id INTEGER PRIMARY KEY, from_digimon_id INTEGER NOT NULL, "
        "to_digimon_id INTEGER NOT NULL, evolution_type TEXT NOT NULL DEFAULT 'normal', "
        "condition TEXT, source TEXT, confidence TEXT DEFAULT 'high', is_primary_line INTEGER DEFAULT 0)"
    )
    # 4-ary tree: every frontier node fans out to 4 fresh children, so depth=3
    # already exceeds even a 50-node budget — the harshest shape for the cap.
    edges = []
    for i in range(N):
        for c in (4 * i + 1, 4 * i + 2, 4 * i + 3, 4 * i + 4):
            if c < N:
                edges.append((len(edges), i, c))
    conn.executemany(
        "INSERT INTO evolution_edge (id, from_digimon_id, to_digimon_id, evolution_type, "
        "condition, source, confidence, is_primary_line) VALUES (?,?,?,?,?,?,?,?)",
        [(i, f, t, "normal", None, "test", "high", 0) for i, f, t in edges],
    )
    conn.commit()

    for budget in (3, 7, 50):
        monkeypatch.setattr(q, "EVOLUTION_NODE_BUDGET", budget)
        monkeypatch.setattr(q, "EVOLUTION_EDGE_BUDGET", 100_000)
        g = q.get_evolution(conn, 0, depth=10)  # depth clamped to 3 internally
        assert g["node_count"] <= budget
        assert g["truncated"] is True  # the tree always exceeds a small budget
    conn.close()


def test_list_bounds(client):
    assert client.get("/api/digimon", params={"limit": 0}).status_code == 422
    assert client.get("/api/digimon", params={"limit": 9999}).status_code == 422
    assert client.get("/api/digimon", params={"offset": -1}).status_code == 422
    assert client.get("/api/digimon", params={"sort": "bogus"}).status_code == 422
    assert client.get("/api/digimon", params={"order": "sideways"}).status_code == 422


def test_sqlite_error_is_stable_500(client, monkeypatch, tmp_path):
    """A corrupt database must yield a clean JSON 500, never a traceback."""
    bad = tmp_path / "corrupt.sqlite"
    bad.write_bytes(b"this is not a sqlite database at all")
    monkeypatch.setenv("DIGIDEX_DB", str(bad))
    resp = client.get("/api/digimon")
    assert resp.status_code == 500
    body = resp.json()
    assert isinstance(body.get("detail"), str)
    assert "Traceback" not in str(body)


def test_search_pagination_pages_do_not_overlap(client):
    """Two SEARCH pages are disjoint slices of one ranking (T5.4/P4)."""
    r = client.get("/api/search", params={"q": "a", "limit": 2, "offset": 0}).json()
    r2 = client.get("/api/search", params={"q": "a", "limit": 2, "offset": 2}).json()
    assert r["total"] == r2["total"] >= 4
    ids1 = _ids(r["items"])
    ids2 = _ids(r2["items"])
    assert ids1 and ids2
    assert set(ids1).isdisjoint(ids2)


# ---------------------------------------------------------------------------
# P0-3: image serving endpoint + first appearance + thumbnail contract
# ---------------------------------------------------------------------------
def test_image_endpoint_404_for_digimon_without_image(client, fixture_db):
    # fixture digimon have no digimon_image rows -> 404 (frontend shows placeholder)
    r = client.get("/api/images/agumon/main_image")
    assert r.status_code == 404


def test_image_endpoint_rejects_bad_kind(client):
    assert client.get("/api/images/agumon/bogus").status_code == 400


def test_image_endpoint_unknown_slug_404(client):
    assert client.get("/api/images/not-a-digimon/main_image").status_code == 404


def test_image_endpoint_serves_local_file(client, fixture_db, tmp_path):
    import struct

    _path, conn = fixture_db
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 32, 32) + b"\x08\x06\x00\x00\x00"
    # P0-1: the API derives the cache root from the DB path (DIGIDEX_DB), and
    # local_path is a RELATIVE value resolved against that root.
    cache_root = Path(_path).parent / "images"
    cache_root.mkdir(parents=True, exist_ok=True)
    (cache_root / "agumon.png").write_bytes(png)
    did = conn.execute("SELECT id FROM digimon WHERE canonical_slug='agumon'").fetchone()["id"]
    conn.execute("DELETE FROM digimon_image WHERE digimon_id=?", [did])  # isolate from prior tests
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path, download_status, content_type)
           VALUES(?, 'main_image', 'https://digi-api.com/x.png', 'agumon.png', 'downloaded', 'image/png')""",
        [did],
    )
    conn.commit()
    r = client.get("/api/images/agumon/main_image")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content == png


def test_image_endpoint_redirects_to_remote_without_local(client, fixture_db):
    _path, conn = fixture_db
    did = conn.execute("SELECT id FROM digimon WHERE canonical_slug='agumon'").fetchone()["id"]
    conn.execute("DELETE FROM digimon_image WHERE digimon_id=?", [did])  # isolate from prior tests
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, download_status)
           VALUES(?, 'main_image', 'https://digi-api.com/images/digimon/w/Agumon.png', 'pending')""",
        [did],
    )
    conn.commit()
    r = client.get("/api/images/agumon/main_image", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "https://digi-api.com/images/digimon/w/Agumon.png"


def test_list_thumbnail_field_is_null_without_cache(client):
    # fixture has no thumbnails -> thumbnail stays null so the UI falls back
    # to the main image / placeholder instead of a dead URL
    items = client.get("/api/digimon", params={"limit": 3}).json()["items"]
    assert all("thumbnail" in it for it in items)
    assert all(it["thumbnail"] is None for it in items)


def test_first_appearance_date_returned_even_without_title(client, fixture_db):
    _path, conn = fixture_db
    did = conn.execute("SELECT id FROM digimon WHERE canonical_slug='agumon'").fetchone()["id"]
    conn.execute("UPDATE digimon SET first_appearance_date='1997', first_appearance_title=NULL WHERE id=?", [did])
    conn.commit()
    d = client.get("/api/digimon/agumon").json()
    assert d["first_appearance"]["date"] == "1997"
    assert d["first_appearance"]["title"] is None


# ---------------------------------------------------------------------------
# P3: search tiers, evolution depth contract, detail include switch, ETag
# ---------------------------------------------------------------------------
def test_search_short_query_keeps_like_path(client):
    """P3: <3-char queries (trigram cannot tokenize them) still hit via LIKE.
    One CJK char and a 2-char Latin prefix must resolve to the same entity
    the exact/long paths find."""
    for q in ("亚", "Ag"):
        r = client.get("/api/search", params={"q": q})
        assert r.status_code == 200, q
        slugs = [i["canonical_slug"] for i in r.json()["items"]]
        assert "agumon" in slugs, (q, slugs)


def test_search_trigram_substring_path(client):
    """P3: a >=3-char substring that is not an exact name resolves through
    the trigram tier (no exact hit to short-circuit it)."""
    r = client.get("/api/search", params={"q": "Agum"})
    assert r.status_code == 200
    slugs = [i["canonical_slug"] for i in r.json()["items"]]
    assert "agumon" in slugs


def test_detail_include_evolution_false(client):
    """P3: ?include_evolution=false returns detail without the BFS payload;
    the default keeps it (backward compatible)."""
    full = client.get("/api/digimon/agumon").json()
    assert full["evolution"] is not None
    assert full["evolution"]["center"] == full["id"]

    light = client.get("/api/digimon/agumon", params={"include_evolution": False}).json()
    assert light["evolution"] is None
    assert light["names"]["en"] == "Agumon"
    assert light["id"] == full["id"]


def test_evolution_depth_contract_fields(client):
    """P3: requested/traversed depths are separated and the truncation level
    is explicit; legacy depth keeps meaning levels actually walked."""
    g = client.get("/api/digimon/agumon/evolution", params={"depth": 2}).json()
    assert g["requested_depth"] == 2
    assert g["traversed_depth"] == g["depth"]
    assert 1 <= g["traversed_depth"] <= 2
    if not g["truncated"]:
        assert g["truncated_at_level"] is None
        assert g["traversed_depth"] == 2
    else:
        assert g["truncated_at_level"] is not None
        assert 1 <= g["truncated_at_level"] <= 2


def test_etag_roundtrip_and_invalidation(client):
    """P3: meta/list/detail/evolution carry a dataset ETag; a matching
    If-None-Match yields 304 with no body."""
    for path, params in (
        ("/api/meta", None),
        ("/api/digimon", {"limit": 3}),
        ("/api/digimon/agumon", None),
        ("/api/digimon/agumon/evolution", {"depth": 1}),
    ):
        r1 = client.get(path, params=params)
        assert r1.status_code == 200, path
        etag = r1.headers.get("etag")
        assert etag, path
        r2 = client.get(path, params=params, headers={"If-None-Match": etag})
        assert r2.status_code == 304, path
        assert r2.content == b"", path


# ---------------------------------------------------------------------------
# D3: rank/None fixes — prefix-first trigram ranking, one-pass search page,
# deterministic list pagination.
# ---------------------------------------------------------------------------
def test_search_trigram_ranks_prefix_match_first(tmp_path):
    """A long-alias / prefixed entity must not outrank the canonical name that
    starts with the query (real DB: Wargre -> WarGreymon, Agum -> Agumon)."""
    from apps.api import queries
    from pipeline.core.models import MatchedEntity
    from pipeline.merge.store import CanonicalStore
    from tests.conftest import _mk, build_fixture_db

    conn = build_fixture_db(tmp_path / "rank.sqlite")
    store = CanonicalStore(conn)
    for slug, en, ja, zh in (
        ("vr-wargrey", "VR-WarGrey", "VR-ウォーグレイ", "VR战斗暴龙兽"),
        ("bushi-agumon", "BushiAgumon", "ブシアグモン", "武士亚古兽"),
    ):
        rec = _mk(slug, en, ja, zh, dapi_id=900 + len(slug))
        store.upsert_entity(MatchedEntity(canonical_slug=slug, records=[rec]))
    store.rebuild_fts()
    conn.commit()

    wargre = [i["canonical_slug"] for i in queries.search_digimon(conn, "Wargre", limit=10)]
    assert wargre[0] == "wargreymon"
    assert "vr-wargrey" in wargre

    agum = [i["canonical_slug"] for i in queries.search_digimon(conn, "Agum", limit=10)]
    assert agum[0] == "agumon"
    assert "bushi-agumon" in agum
    conn.close()


def test_search_page_one_pass_equivalence(fixture_db):
    """search_page (used by /api/search) returns exactly the two-step result."""
    from apps.api import queries

    _path, conn = fixture_db
    cases = [
        ("Agumon", {}),
        ("a", {"limit": 2, "offset": 2}),
        ("Grey", {"level": "ultimate", "limit": 5}),
        ("亚", {"limit": 3}),
    ]
    for q, kw in cases:
        filters = {k: v for k, v in kw.items() if k not in ("limit", "offset")}
        page, total = queries.search_page(conn, q, **kw)
        two_step = queries.search_digimon(conn, q, **kw)
        assert [i["id"] for i in page] == [i["id"] for i in two_step], q
        assert total == queries.search_count(conn, q, **filters), q


def test_list_pagination_tie_break_is_deterministic(tmp_path):
    """Duplicate name_en values must not make LIMIT/OFFSET pages repeat or skip
    rows; the id tie-breaker keeps pages stable and complete."""
    from apps.api import queries
    from pipeline.core.models import MatchedEntity
    from pipeline.merge.store import CanonicalStore
    from tests.conftest import _mk, build_fixture_db

    conn = build_fixture_db(tmp_path / "ties.sqlite")
    store = CanonicalStore(conn)
    dup = _mk("agumon-alt", "Agumon", "アグモン亜種", "亚古兽亚种", dapi_id=77)
    store.upsert_entity(MatchedEntity(canonical_slug="agumon-alt", records=[dup]))
    store.rebuild_fts()
    conn.commit()

    total = queries.count_digimon(conn)
    ids = []
    for offset in range(0, total, 2):
        ids += [r["id"] for r in queries.list_digimon(conn, limit=2, offset=offset, sort="name")]
    assert len(ids) == total and len(set(ids)) == total
    # repeating the same page yields the same order
    first = [r["id"] for r in queries.list_digimon(conn, limit=2, offset=2, sort="name")]
    assert first == [r["id"] for r in queries.list_digimon(conn, limit=2, offset=2, sort="name")]
    # sort=level (many ties) also pages without overlap
    level_ids = []
    for offset in range(0, total, 3):
        level_ids += [r["id"] for r in queries.list_digimon(conn, limit=3, offset=offset, sort="level")]
    assert len(level_ids) == total and len(set(level_ids)) == total
    conn.close()


def test_trigram_successful_empty_does_not_rescan_like(fixture_db, monkeypatch):
    """A successful trigram miss is authoritative (no extra full LIKE scan)."""
    from apps.api import queries

    _path, conn = fixture_db
    calls = {"trigram": 0, "like": 0}
    real_trigram = queries._search_via_trigram
    real_like = queries._search_via_like

    def trigram(*a, **k):
        calls["trigram"] += 1
        return real_trigram(*a, **k)

    def like(*a, **k):
        calls["like"] += 1
        return real_like(*a, **k)

    monkeypatch.setattr(queries, "_search_via_trigram", trigram)
    monkeypatch.setattr(queries, "_search_via_like", like)
    assert queries.search_digimon(conn, "NoSuchMon", limit=10) == []
    assert calls == {"trigram": 1, "like": 0}


def test_trigram_absent_falls_back_to_like(tmp_path):
    """Legacy DB without digimon_fts_trg still finds >=3-char substrings via LIKE."""
    from apps.api import queries
    from tests.conftest import build_fixture_db

    conn = build_fixture_db(tmp_path / "legacy.sqlite")
    conn.execute("DROP TABLE digimon_fts_trg")
    conn.commit()
    slugs = [i["canonical_slug"] for i in queries.search_digimon(conn, "Agum", limit=10)]
    assert "agumon" in slugs
    conn.close()


# ---------------------------------------------------------------------------
# Helium P0/P1 remediation: oversized ids, image safety, boolean contract,
# special-character DB paths, evolution budget truncation.
# ---------------------------------------------------------------------------
def test_oversized_ids_never_500(client):
    huge_5000 = "9" * 5000
    big_25 = "9" * 25
    # detail by huge numeric ident -> slug lookup -> 404 (no ValueError 500)
    assert client.get(f"/api/digimon/{huge_5000}").status_code in (404, 414, 422)
    assert client.get(f"/api/digimon/{big_25}").status_code == 404
    # by-id drops invalid/oversized tokens and keeps valid ones
    r = client.get("/api/digimon/by-id", params={"ids": f"1,{huge_5000},{big_25},²"})
    assert r.status_code == 200
    assert [i["id"] for i in r.json()["items"]] == [1]
    # offset beyond SQLite's 64-bit bind range is rejected by validation
    assert client.get("/api/digimon", params={"offset": big_25}).status_code == 422
    # by-id caps at 500 valid ids even with a huge token list
    many = ",".join(str(i) for i in range(1, 601))
    r = client.get("/api/digimon/by-id", params={"ids": many})
    assert r.status_code == 200
    assert len(r.json()["items"]) <= 500


def test_bool_fields_are_json_booleans(client):
    items = client.get("/api/digimon", params={"limit": 5}).json()["items"]
    assert items
    for it in items:
        for key in ("x_antibody", "is_official_reference", "is_extended"):
            assert isinstance(it[key], bool), (key, it[key])
    d = client.get("/api/digimon/agumon").json()
    assert isinstance(d["x_antibody"], bool)
    assert isinstance(d["is_official_reference"], bool)
    for t in d["types"]:
        assert isinstance(t["is_primary"], bool)
    for a in d["aliases"]:
        assert isinstance(a["verified"], bool)
    for sk in d["skills"]:
        assert isinstance(sk["is_signature"], bool)
    for img in d["images"]:
        assert img["transparent"] is None or isinstance(img["transparent"], bool)
    # list item now carries level_2 (typed in the frontend)
    assert "level_2" in items[0]


def _temp_image_client(tmp_path, monkeypatch, *, remote_url=None, local_rel=None,
                       content_type=None, license_note=None, payload=b"\x89PNG\r\n\x1a\n" + b"0" * 16):
    import pytest as _pytest
    from fastapi.testclient import TestClient

    from apps.api.main import app
    from tests.conftest import build_fixture_db

    db = tmp_path / "db #1" / "digidex.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = build_fixture_db(db)
    did = conn.execute("SELECT id FROM digimon WHERE canonical_slug='agumon'").fetchone()[0]
    if local_rel is not None:
        croot = db.parent / "images"
        p = croot / local_rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
    conn.execute("DELETE FROM digimon_image WHERE digimon_id=?", [did])
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path,
           download_status, content_type, license_note) VALUES(?,?,?,?,?,?,?)""",
        [did, "main_image", remote_url, local_rel,
         "downloaded" if local_rel else "pending", content_type, license_note],
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    return TestClient(app), _pytest


def test_image_endpoint_blocks_non_http_remote_urls(tmp_path, monkeypatch):
    c, _ = _temp_image_client(tmp_path, monkeypatch, remote_url="javascript:alert(1)")
    with c:
        r = c.get("/api/images/agumon/main_image", follow_redirects=False)
        assert r.status_code == 404
    c2, _ = _temp_image_client(tmp_path / "2", monkeypatch, remote_url="file:///etc/passwd")
    with c2:
        assert c2.get("/api/images/agumon/main_image", follow_redirects=False).status_code == 404


def test_image_endpoint_mime_whitelist_and_nosniff(tmp_path, monkeypatch):
    c, _ = _temp_image_client(
        tmp_path, monkeypatch, remote_url="https://digi-api.com/x.png",
        local_rel="agumon.png", content_type="image/png",
    )
    with c:
        r = c.get("/api/images/agumon/main_image")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/png")
        assert r.headers["x-content-type-options"] == "nosniff"
    c2, _ = _temp_image_client(
        tmp_path / "danger", monkeypatch, remote_url="https://digi-api.com/x.png",
        local_rel="agumon.png", content_type="text/html",
    )
    with c2:
        r = c2.get("/api/images/agumon/main_image")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/octet-stream")
        assert r.headers["x-content-type-options"] == "nosniff"
        assert "attachment" in r.headers.get("content-disposition", "")
    c3, _ = _temp_image_client(
        tmp_path / "svg", monkeypatch, remote_url="https://digi-api.com/x.png",
        local_rel="agumon.svg", content_type="image/svg+xml",
    )
    with c3:
        r = c3.get("/api/images/agumon/main_image")
        assert r.headers["content-type"].startswith("application/octet-stream")
        assert "attachment" in r.headers.get("content-disposition", "")


def test_has_cjk_representative_characters():
    from apps.api.queries import _has_cjk

    assert _has_cjk("Agumon") is False
    assert _has_cjk("123-abc") is False
    assert _has_cjk(" ") is False
    assert _has_cjk("アグモン") is True
    assert _has_cjk("あぐもん") is True
    assert _has_cjk("亚古兽") is True
    assert _has_cjk("A亚B") is True


def test_special_character_db_path_works_end_to_end(tmp_path, monkeypatch):
    """DB paths containing '#', '%' and spaces must open read-only cleanly."""
    from fastapi.testclient import TestClient

    from apps.api.main import app
    from pipeline.core.manifest import consistency_report
    from pipeline.core.schema import connect_readonly, readonly_uri
    from scripts import diagnose
    from tests.conftest import build_fixture_db

    db = tmp_path / "dir #1 %20 spaced" / "digidex.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = build_fixture_db(db)
    conn.close()
    assert readonly_uri(db).startswith("file:///")
    ro = connect_readonly(db)
    assert ro.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 6
    ro.close()
    info = diagnose._db_info(db)
    assert info.get("exists") is True and "error" not in info
    cons = consistency_report(db)
    assert cons["db_exists"] is True
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    with TestClient(app) as c:
        r = c.get("/api/meta")
        assert r.status_code == 200 and r.json()["counts"]["total"] == 6


def _mk_evolution_db(tmp_path):
    from pipeline.core.schema import connect, create_schema

    db = tmp_path / "evo.sqlite"
    conn = connect(db)
    create_schema(conn)
    return conn


def test_evolution_edge_budget_sets_truncated_when_overflowing(tmp_path):
    """A layer with more unseen edges than the remaining budget must report
    truncated=True (the old LIMIT remaining_edges hid the overflow)."""
    from apps.api import queries

    conn = _mk_evolution_db(tmp_path)
    # center 1 + 51 nodes => node budget (500) is never reached
    n_nodes = 52
    conn.executemany(
        "INSERT INTO digimon(id, canonical_slug) VALUES(?,?)",
        [[i, f"d{i}"] for i in range(1, n_nodes + 1)],
    )
    edges = [(1, j, "normal", "synthetic") for j in range(2, n_nodes + 1)]
    # add more same-layer edges than the remaining budget after layer 1
    remaining_needed = (queries.EVOLUTION_EDGE_BUDGET - (n_nodes - 1)) + 6
    pairs = [(a, b) for a in range(2, n_nodes + 1) for b in range(2, n_nodes + 1) if a != b]
    for a, b in pairs[:remaining_needed]:
        edges.append((a, b, "normal", "synthetic"))
    conn.executemany(
        "INSERT INTO evolution_edge(from_digimon_id,to_digimon_id,evolution_type,source) VALUES(?,?,?,?)",
        edges,
    )
    conn.commit()
    g = queries.get_evolution(conn, 1, depth=2)
    assert g["edge_count"] <= queries.EVOLUTION_EDGE_BUDGET
    assert g["truncated"] is True
    assert g["dropped_edges"] >= 6
    conn.close()


def test_evolution_seen_back_edges_do_not_hide_new_edges(tmp_path):
    """Seen back-edges returned again in a later layer must not fill the fetch
    window and silently mask unseen edges (old LIMIT remaining_edges bug)."""
    from apps.api import queries

    conn = _mk_evolution_db(tmp_path)
    n_layer1 = 10  # nodes 2..11
    conn.executemany(
        "INSERT INTO digimon(id, canonical_slug) VALUES(?,?)",
        [[i, f"d{i}"] for i in range(1, n_layer1 + 2)],
    )
    edges = []
    # layer 1: 2400 edges from center 1 to the 10 layer-1 nodes (under the 2500
    # edge budget). In layer 2 these are all returned again as seen back-edges.
    for k in range(240):
        for j in range(2, n_layer1 + 2):
            edges.append((1, j, f"t{k}", "synthetic"))
    conn.executemany(
        "INSERT INTO evolution_edge(from_digimon_id,to_digimon_id,evolution_type,source) VALUES(?,?,?,?)",
        edges,
    )
    # unseen same-layer edges among the layer-1 nodes (inserted last => higher ids)
    for a in range(2, n_layer1 + 1):
        conn.execute(
            "INSERT INTO evolution_edge(from_digimon_id,to_digimon_id,evolution_type,source) VALUES(?,?,?,?)",
            [a, a + 1, "layer2", "synthetic"],
        )
    conn.commit()
    g = queries.get_evolution(conn, 1, depth=2)
    seen_layer2 = {
        (e["from"], e["to"]) for e in g["edges"] if e["evolution_type"] == "layer2"
    }
    # the old LIMIT 100 window fetched only seen back-edges (2400 of them) and
    # returned zero layer-2 edges without flagging truncation.
    assert len(seen_layer2) == 9
    assert g["truncated"] is False
    conn.close()


def test_search_filters_handle_more_than_1000_ranked_ids(fixture_db):
    """The id filter is chunked, so >1000 ranked ids never exceed SQLite's
    bound-variable limit; ranking order is preserved."""
    from apps.api import queries

    _path, conn = fixture_db
    ranked = [i["id"] for i in conn.execute("SELECT id FROM digimon ORDER BY id")]
    ranked = (ranked * (1200 // len(ranked) + 1))[:1200]  # >1000 ids, duplicates kept
    out = queries._apply_search_filters(conn, ranked, level="child")
    child_ids = {r[0] for r in conn.execute("SELECT id FROM digimon WHERE level='child'")}
    assert out == [i for i in ranked if i in child_ids]
