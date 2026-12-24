"""Helium P0/P1 data-integrity fixes (store/provenance/resolver/relations).

All tests are synthetic and hermetic: temporary DBs only, no network, no real
data files.
"""
from __future__ import annotations

from pathlib import Path

from pipeline.core.models import MatchedEntity, SourceDigimon, SourceName
from pipeline.core.schema import connect, create_schema
from pipeline.matching.matcher import Matcher
from pipeline.merge.relations import infer_relations
from pipeline.merge.resolver import EvolutionResolver
from pipeline.merge.store import CanonicalStore, _pick_name
from pipeline.sources.digidb import import_game_stats
from tests.conftest import _mk


def _db(tmp_path: Path):
    conn = connect(tmp_path / "t.sqlite")
    create_schema(conn)
    return conn


def test_pick_name_unknown_status_falls_back_to_unverified(tmp_path):
    names = [
        SourceName("Agumon", "en", status="legacy_unknown", source="x"),
        SourceName("Agumon", "en", status="official", source="y"),
    ]
    picked = _pick_name(names, "en")
    assert picked is not None and picked.source == "y"
    only_unknown = [SourceName("Test", "en", status="legacy_unknown", source="x")]
    assert _pick_name(only_unknown, "en") is not None
    # a full upsert with only an unknown status must not crash the merge
    conn = _db(tmp_path)
    rec = SourceDigimon(source="dapi", source_id="1",
                        names=[SourceName("Testmon", "en", status="legacy_unknown", source="dapi")],
                        extra={})
    CanonicalStore(conn, run_id="r1").upsert_entity(
        MatchedEntity(canonical_slug="testmon", records=[rec])
    )
    conn.commit()
    row = conn.execute("SELECT name_en FROM digimon WHERE canonical_slug='testmon'").fetchone()
    conn.close()
    assert row is not None and row["name_en"] == "Testmon"


def test_provenance_updates_value_hash_and_run_on_resync(tmp_path):
    conn = _db(tmp_path)
    rec1 = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, level="child")
    CanonicalStore(conn, run_id="run-1").upsert_entity(
        MatchedEntity(canonical_slug="agumon", records=[rec1])
    )
    conn.commit()
    first = conn.execute(
        "SELECT value_hash, run_id FROM provenance WHERE entity_type='digimon' "
        "AND field='level' AND source='dapi'"
    ).fetchone()
    count_first = conn.execute("SELECT COUNT(*) FROM provenance").fetchone()[0]
    assert first["run_id"] == "run-1"

    rec2 = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, level="adult")
    CanonicalStore(conn, run_id="run-2").upsert_entity(
        MatchedEntity(canonical_slug="agumon", records=[rec2])
    )
    conn.commit()
    rows = conn.execute(
        "SELECT value_hash, run_id FROM provenance WHERE entity_type='digimon' "
        "AND field='level' AND source='dapi'"
    ).fetchall()
    assert len(rows) == 1  # no duplicate row
    assert rows[0]["run_id"] == "run-2"
    assert rows[0]["value_hash"] != first["value_hash"]
    assert conn.execute("SELECT COUNT(*) FROM provenance").fetchone()[0] == count_first
    conn.close()


def test_merge_image_cache_index_deterministic_and_single_scan(tmp_path, monkeypatch):
    cache_root = tmp_path / "images"
    cache_root.mkdir()
    (cache_root / "digi_00001_bbbb.png").write_bytes(b"b")
    (cache_root / "digi_00001_aaaa.png").write_bytes(b"a")
    (cache_root / "digi_00001_zzzz").mkdir()  # directories are ignored
    monkeypatch.setenv("DIGIDEX_IMAGES_DIR", str(cache_root))

    scans = {"n": 0}
    real_iterdir = Path.iterdir

    def counting_iterdir(self):
        if Path(self) == cache_root:
            scans["n"] += 1
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", counting_iterdir)
    conn = _db(tmp_path)
    store = CanonicalStore(conn, run_id="r1")
    rec1 = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1)
    rec1.image_url = "https://digi-api.com/a.png"
    rec2 = _mk("greymon", "Greymon", "グレイモン", "暴龙兽", dapi_id=2)
    rec2.image_url = "https://digi-api.com/b.png"
    store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec1]))
    store.upsert_entity(MatchedEntity(canonical_slug="greymon", records=[rec2]))
    conn.commit()
    rows = {
        r["digimon_id"]: dict(r)
        for r in conn.execute("SELECT digimon_id, local_path, download_status FROM digimon_image")
    }
    assert rows[1]["local_path"] == "digi_00001_aaaa.png"
    assert rows[1]["download_status"] == "downloaded"
    assert rows[2]["local_path"] is None and rows[2]["download_status"] == "pending"
    assert scans["n"] == 1  # one directory scan for both entities
    conn.close()


def test_resolver_traditional_chinese_and_non_ascii_digits(tmp_path):
    conn = _db(tmp_path)
    conn.execute(
        "INSERT INTO digimon(id, canonical_slug, name_zh_cn, name_en, name_ja, dapi_id) "
        "VALUES(1,'agumon','亚古兽','Agumon','アグモン',1)"
    )
    conn.commit()
    resolver = EvolutionResolver(conn)
    assert resolver.resolve_source("digimons_net", "亞古獸") == 1
    assert resolver.resolve_source("wikimon", "亞古獸") == 1
    assert resolver.resolve_source("dapi", "1") == 1
    assert resolver.resolve_source("dapi", "²") is None  # non-ASCII digit never int()s
    conn.close()


def test_infer_relations_idempotent_and_fingerprint_dedup(tmp_path):
    conn = _db(tmp_path)
    conn.executemany(
        "INSERT INTO digimon(id, canonical_slug) VALUES(?,?)",
        [(1, "wargreymon"), (2, "wargreymon-x-antibody"), (3, "ghostmon-x-antibody")],
    )
    conn.commit()
    assert infer_relations(conn) == 1  # relation added; missing-base only queues review
    assert conn.execute("SELECT COUNT(*) FROM digimon_relation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM manual_review_queue").fetchone()[0] == 1
    # second run: no duplicate relation, no duplicate review item, returns 0
    assert infer_relations(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM digimon_relation").fetchone()[0] == 1
    q = conn.execute("SELECT fingerprint FROM manual_review_queue").fetchall()
    assert len(q) == 1 and q[0]["fingerprint"]
    conn.close()


def test_import_game_stats_review_is_deduplicated(tmp_path):
    conn = _db(tmp_path)
    conn.execute("INSERT INTO digimon(id, canonical_slug, name_en) VALUES(1,'agumon','Agumon')")
    conn.commit()
    unmatched = SourceDigimon(
        source="digidb", source_id="99",
        names=[SourceName("Unknownmon", "en", status="community", source="digidb")],
        extra={"game": "Digimon Story: Cyber Sleuth", "game_short": "cyber-sleuth",
               "game_stats": {"hp": 100}},
    )
    matched = SourceDigimon(
        source="digidb", source_id="1",
        names=[SourceName("Agumon", "en", status="community", source="digidb")],
        extra={"game": "Digimon Story: Cyber Sleuth", "game_short": "cyber-sleuth",
               "game_stats": {"hp": 1030}},
    )
    import_game_stats(conn, [unmatched, matched])
    import_game_stats(conn, [unmatched, matched])
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM manual_review_queue").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM game_digimon_stats").fetchone()[0] == 1
    fp = conn.execute("SELECT fingerprint FROM manual_review_queue").fetchone()[0]
    assert fp and len(fp) == 64
    conn.close()


def test_ambiguous_fingerprint_independent_of_seed_order():
    def make(order):
        m = Matcher()
        official = SourceDigimon(
            source="official", source_id="agumon",
            names=[SourceName("Agumon", "en", status="official", source="official"),
                   SourceName("亚古兽", "zh_cn", status="official", source="official")],
            extra={},
        )
        wikimon = SourceDigimon(
            source="wikimon", source_id="Agumon (2006 Anime Version)",
            names=[SourceName("Agumon (2006 Anime Version)", "en", status="community", source="wikimon"),
                   SourceName("亚古兽", "zh_cn", status="community", source="wikimon")],
            extra={},
        )
        items = [("agumon", official), ("agumon-2006", wikimon)]
        for slug, rec in (items if order else list(reversed(items))):
            m.seed_entity(slug, rec)
        rec = SourceDigimon(
            source="digimons_net", source_id="agumon-2006x",
            names=[SourceName("亚古兽", "zh_cn", status="community", source="digimons_net")],
            extra={},
        )
        assert m.add(rec) == "needs-review"
        return m.review_queue[0]

    a, b = make(True), make(False)
    assert a["fingerprint"] == b["fingerprint"]
    assert a["candidates"] == b["candidates"] == ["agumon", "agumon-2006"]


def test_digimons_net_raw_index_does_not_overwrite_records_json(tmp_path, monkeypatch):
    """The sort-index slug list is written as records_index.json, never as
    records.json (which must hold the SourceDigimon dict schema for load_records)."""
    import pipeline.core.request as rq
    import pipeline.sources.base as base
    from pipeline.sources import digimons_net

    raw_dir = tmp_path / "digimons_net"
    raw_dir.mkdir()
    monkeypatch.setitem(base.RAW_SOURCES, "digimons_net", raw_dir)
    html = (
        '<table><tr><td><a href="/digimon/agumon/index.html">x</a></td>'
        "<td>Child</td><td>アグモン</td><td>Agumon</td><td>亚古兽</td></tr></table>"
    )

    class FakeFetcher:
        def __init__(self, *a, **k):
            self._cache_dir = None

        def get(self, url, **k):
            class Resp:
                text = html

            return Resp()

        def close(self):
            pass

    monkeypatch.setattr(rq, "Fetcher", FakeFetcher)
    adapter = digimons_net.DigimonsNetAdapter()
    from types import SimpleNamespace

    records = adapter.fetch(SimpleNamespace(_cache_dir=None), force=False)
    assert len(records) == 1
    assert (raw_dir / "records_index.json").exists()
    assert not (raw_dir / "records.json").exists()
    assert adapter.fetch_report and adapter.fetch_report["raw_completeness"] is True
