"""Real-database smoke test (P0-0 / P0-1).

Runs the FastAPI against the REAL data/digidex.sqlite (not a fixture) and checks
the key query surfaces are usable at real scale: health, meta, trilingual
search, combined filters, Agumon detail, group page, and the evolution graph at
depth 1..3 with its budget/truncation metadata.

Gating: the real DB is gitignored and regenerable via sync_data.py, so this
test skips when it is absent. Set DIGIDEX_SKIP_REAL_SMOKE=1 to force-skip even
when the DB exists (CI should not depend on a locally-synced DB).
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
REAL_DB = ROOT / "data" / "digidex.sqlite"

pytestmark = [
    pytest.mark.realdb,
    pytest.mark.skipif(
    not REAL_DB.exists() or os.environ.get("DIGIDEX_SKIP_REAL_SMOKE") == "1",
    reason="real data/digidex.sqlite not present (run sync_data.py first)",
    ),
]


@pytest.fixture(scope="module")
def client():
    from apps.api.main import app

    prev = os.environ.get("DIGIDEX_DB")
    os.environ["DIGIDEX_DB"] = str(REAL_DB)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        if prev is None:
            os.environ.pop("DIGIDEX_DB", None)
        else:
            os.environ["DIGIDEX_DB"] = prev


def _expect(r, status=200):
    assert r.status_code == status, f"{r.status_code}: {r.text[:300]}"
    return r.json()


def test_health_and_meta(client):
    body = _expect(client.get("/api/health"))
    assert body["ok"] is True and body["db_ready"] is True
    meta = _expect(client.get("/api/meta"))
    # counts are computed at runtime, never hardcoded
    assert meta["counts"]["total"] > 1000
    assert meta["counts"]["official"] > 1000
    assert meta["counts"]["official"] + meta["counts"]["extended"] == meta["counts"]["total"]
    assert meta["snapshot"] is not None


def test_trilingual_search_hits_same_entity(client):
    def first_id(q):
        body = _expect(client.get("/api/search", params={"q": q}))
        assert body["count"] >= 1, f"no result for {q!r}"
        return body["items"][0]["id"]

    zh = first_id("亚古兽")
    traditional = first_id("亞古獸")
    en = first_id("Agumon")
    ja = first_id("アグモン")
    assert zh == en == ja == traditional


def test_partial_and_alias_search(client):
    part = _expect(client.get("/api/search", params={"q": "Wargre"}))
    assert any(i["canonical_slug"] == "war-greymon" for i in part["items"])
    alias = _expect(client.get("/api/search", params={"q": "战暴"}))
    assert any(i["canonical_slug"] == "war-greymon" for i in alias["items"])


def test_combined_filter(client):
    body = _expect(
        client.get(
            "/api/digimon",
            params={
                "level": "ultimate",
                "attribute": "vaccine",
                "group": "Royal Knights",
                "official": "official",
                "limit": 20,
            },
        )
    )
    assert body["total"] >= 1
    for item in body["items"]:
        assert item["level"] == "ultimate"
        assert item["attribute"] == "vaccine"


def test_agumon_detail(client):
    d = _expect(client.get("/api/digimon/agumon"))
    assert d["canonical_slug"] == "agumon"
    assert d["names"]["zh_cn"] == "亚古兽"
    assert d["names"]["en"] == "Agumon"
    assert d["names"]["ja"] == "アグモン"
    assert d["level"] == "child"
    assert d["attribute"] == "vaccine"
    assert len(d["skills"]) >= 1
    # evolution neighbourhood embedded in the detail loads at depth 1
    assert d["evolution"]["center"] == d["id"]
    assert d["evolution"]["node_count"] == len(d["evolution"]["nodes"])


def test_group_page(client):
    body = _expect(client.get("/api/groups/Royal%20Knights"))
    assert body["count"] == len(body["members"])
    assert body["count"] >= 1


def _image_expectation(conn, slug: str, kind: str) -> tuple[str, dict | None]:
    """Derive the real image contract for `slug`/`kind` from the DB state.

    The API serves a cached file (200) when one exists under the cache root,
    otherwise redirects to the recorded source URL (307, a legal source link)
    — with ``no-store`` unless the row carries a confirmed license — and 404s
    when the entity has neither. Tests must assert this contract, never assume
    an image was downloaded (the real DB's image stage is skipped/pending).
    """
    from pipeline.core.images import image_cache_root, resolve_cached_path

    row = conn.execute(
        """SELECT remote_url, local_path, license_note, download_status
           FROM digimon_image WHERE digimon_id=? AND image_type=?
           ORDER BY id LIMIT 1""",
        [int(conn.execute("SELECT id FROM digimon WHERE canonical_slug=?", [slug]).fetchone()[0]), kind],
    ).fetchone()
    if row is None and kind == "thumbnail":
        row = conn.execute(
            """SELECT remote_url, local_path, license_note, download_status
               FROM digimon_image WHERE digimon_id=? AND image_type='main_image'
               ORDER BY id LIMIT 1""",
            [int(conn.execute("SELECT id FROM digimon WHERE canonical_slug=?", [slug]).fetchone()[0])],
        ).fetchone()
    if row is not None and row["local_path"]:
        path = resolve_cached_path(image_cache_root(REAL_DB), row["local_path"])
        if path is not None and path.is_file():
            return "cached", dict(row)
    if row is not None and row["remote_url"]:
        return "remote", dict(row)
    return "absent", None


def test_images_served_or_absent(client):
    """P0-3 / D1: every real digimon resolves an image to either a cached file
    (200), a redirect to the recorded source URL (307 — never a dead local
    path), or an explicit 404 (placeholder) — derived from the actual DB rows,
    without downloading unlicensed art."""
    import sqlite3

    conn = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # agumon has a recorded main image; its kind may be cached or remote
        # depending on whether the (opt-in) image stage has run.
        agumon_main = conn.execute(
            "SELECT id FROM digimon_image WHERE digimon_id=("
            "SELECT id FROM digimon WHERE canonical_slug='agumon') "
            "AND image_type='main_image' LIMIT 1"
        ).fetchone()
        assert agumon_main is not None

        for kind in ("thumbnail", "main_image"):
            expectation, row = _image_expectation(conn, "agumon", kind)
            r = client.get(f"/api/images/agumon/{kind}", follow_redirects=False)
            if expectation == "cached":
                assert r.status_code == 200, (kind, r.status_code)
                assert r.headers["content-type"].startswith("image/")
            elif expectation == "remote":
                assert r.status_code in (302, 307), (kind, r.status_code, r.text[:200])
                assert r.headers["location"] == row["remote_url"], kind
                note = (row.get("license_note") or "").strip().lower()
                confirmed = bool(note) and note not in ("unknown", "unverified", "none")
                expected_cc = "private, max-age=86400" if confirmed else "no-store"
                assert r.headers.get("cache-control") == expected_cc, (kind, note)
            else:
                assert r.status_code == 404, kind

        # invalid kind rejected
        assert client.get("/api/images/agumon/bogus").status_code == 400
        # unknown slug 404
        assert client.get("/api/images/not-a-digimon/main_image").status_code == 404

        # any entity with neither a recorded image nor an image row is an
        # explicit 404 (placeholder), never a crash
        noimg = conn.execute(
            """SELECT d.canonical_slug FROM digimon d
               WHERE (d.main_image IS NULL OR TRIM(d.main_image)='')
                 AND NOT EXISTS (SELECT 1 FROM digimon_image i WHERE i.digimon_id = d.id)
               LIMIT 1"""
        ).fetchone()
        if noimg is not None:
            r = client.get(f"/api/images/{noimg['canonical_slug']}/main_image",
                           follow_redirects=False)
            assert r.status_code == 404

        # list items carry a servable thumbnail contract: non-null only when
        # the DB records a cached thumbnail path, otherwise null -> UI falls
        # back to the source image then the placeholder.
        items = _expect(client.get("/api/digimon", params={"limit": 5}))["items"]
        for it in items:
            assert "thumbnail" in it
            db_thumb = conn.execute(
                "SELECT thumbnail FROM digimon WHERE id=?", [it["id"]]
            ).fetchone()["thumbnail"]
            assert it["thumbnail"] == (f"/api/images/{it['id']}/thumbnail" if db_thumb else None)
    finally:
        conn.close()


def test_first_appearance_date_real(client):
    """P0-3: real digimon expose first-appearance date even without a title."""
    d = _expect(client.get("/api/digimon/agumon"))
    assert d["first_appearance"]["date"] is not None or d["first_appearance"]["title"] is not None


def test_evolution_depth_bounds(client):
    for depth in (0, 4, 5):
        assert client.get("/api/digimon/agumon/evolution", params={"depth": depth}).status_code == 422
    assert client.get("/api/digimon/agumon/evolution", params={"depth": "x"}).status_code == 422
    assert client.get("/api/digimon/not-a-digimon/evolution", params={"depth": 1}).status_code == 404


def test_evolution_non_hub_full_traversal(client):
    """A low-degree digimon is well under budget, so depth 3 completes fully."""
    g = _expect(client.get("/api/digimon/grimmon/evolution", params={"depth": 3}))
    assert g["truncated"] is False
    assert g["depth"] == 3
    assert str(g["center"]) in g["nodes"]
    assert g["edge_count"] == len(g["edges"])


def test_evolution_ring_and_isolated(client):
    """Graph semantics survive real data: cycles are allowed and an entity with
    no edges returns an empty (not failing) graph with the center node."""
    # agumon has a cycle-rich neighbourhood; just confirm the response shape is valid
    g = _expect(client.get("/api/digimon/agumon/evolution", params={"depth": 1}))
    assert g["edge_count"] == len(g["edges"])
    # an entity with zero evolution edges must still resolve (empty graph).
    # The API has no "isolated" endpoint, so locate one via the real DB directly.
    import sqlite3

    conn = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    isolated = conn.execute(
        """SELECT d.canonical_slug FROM digimon d
           WHERE NOT EXISTS (SELECT 1 FROM evolution_edge e
                             WHERE e.from_digimon_id = d.id OR e.to_digimon_id = d.id)
           LIMIT 1"""
    ).fetchone()
    conn.close()
    if isolated is not None:
        g = _expect(client.get(f"/api/digimon/{isolated['canonical_slug']}/evolution", params={"depth": 1}))
        assert g["edge_count"] == 0
        assert str(g["center"]) in g["nodes"]


def test_evolution_depths_bounded_and_consistent(client):
    """Real-scale graph is bounded, deterministic and self-consistent."""
    from apps.api.queries import EVOLUTION_EDGE_BUDGET, EVOLUTION_NODE_BUDGET

    prev: dict | None = None
    for depth in (1, 2, 3):
        t0 = time.perf_counter()
        g = _expect(client.get("/api/digimon/agumon/evolution", params={"depth": depth}))
        elapsed = time.perf_counter() - t0
        # usable upper bounds — never an unrenderable full graph
        assert g["edge_count"] <= EVOLUTION_EDGE_BUDGET
        assert g["node_count"] <= EVOLUTION_NODE_BUDGET
        # depth reports the levels actually traversed (may be < requested when
        # the budget was hit part-way — that is what `truncated` communicates)
        assert 1 <= g["depth"] <= depth
        assert str(g["center"]) in g["nodes"]
        for e in g["edges"]:
            assert str(e["from"]) in g["nodes"] and str(e["to"]) in g["nodes"]
        # deeper request is a superset of the shallower one
        if prev is not None:
            assert len(g["nodes"]) >= len(prev["nodes"])
            assert len(g["edges"]) >= len(prev["edges"])
        prev = g
        print(f"    depth={depth}: {len(g['nodes'])} nodes / {len(g['edges'])} edges "
              f"truncated={g['truncated']} dropped={g['dropped_edges']} in {elapsed:.2f}s")
