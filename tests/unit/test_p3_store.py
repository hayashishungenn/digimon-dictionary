"""P3 canonical store safety regressions (synthetic temp SQLite only)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from pipeline.core.models import MatchedEntity, SourceDigimon, SourceName, SourceSkill
from pipeline.core.schema import connect, create_schema
from pipeline.merge.store import CanonicalStore
from tests.conftest import _mk


def _db(tmp_path: Path):
    conn = connect(tmp_path / "t.sqlite")
    create_schema(conn)
    return conn


def _rec(source="dapi", sid="1", en="Agumon", **kw) -> SourceDigimon:
    rec = SourceDigimon(
        source=source, source_id=sid,
        names=[SourceName(en, "en", status="community", source=source)],
        extra=kw.pop("extra", {}),
    )
    for k, v in kw.items():
        setattr(rec, k, v)
    return rec


def test_keyless_skill_cache_invalidated_after_rollback_and_cross_store_dedup(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        skill = SourceSkill(names={}, descriptions={"en": "Flame", "zh_cn": "火焰"}, source="dapi")
        conn.execute("BEGIN")
        first = store._ensure_skill(skill)
        conn.rollback()
        # simulate a stale cached id left after rollback (row no longer exists)
        for sig in list(store._keyless_skill_ids):
            store._keyless_skill_ids[sig] = 999_999
        second = store._ensure_skill(skill)
        conn.commit()
        assert second != 999_999 and second != first or second == 1
        assert conn.execute("SELECT COUNT(*) FROM skill WHERE match_key IS NULL").fetchone()[0] == 1
        # a fresh store must find the existing DB row instead of duplicating it
        third = CanonicalStore(conn, run_id="r2")._ensure_skill(skill)
        assert third == second
        assert conn.execute("SELECT COUNT(*) FROM skill WHERE match_key IS NULL").fetchone()[0] == 1
    finally:
        conn.close()


def test_coverage_audit_parseable_lost_vs_unparseable(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        rec = _rec("dapi", "1", "Agumon", level="Rookie")
        rec.level_raw = "Rookie"
        did = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        # simulate a bug where the parseable enum was lost in the DB column
        conn.execute("UPDATE digimon SET level='unknown' WHERE id=?", [did])
        store._record_coverage(did, [rec])
        row = conn.execute(
            "SELECT status FROM field_coverage WHERE digimon_id=? AND field='level'", [did]
        ).fetchone()
        assert row["status"] == "sync_failure"
        # unparseable raw value is genuinely no_level
        rec2 = _rec("dapi", "2", "Bogusmon", level="NotALevel")
        rec2.level_raw = "NotALevel"
        did2 = store.upsert_entity(MatchedEntity(canonical_slug="bogusmon", records=[rec2]))
        store._record_coverage(did2, [rec2])
        row2 = conn.execute(
            "SELECT status FROM field_coverage WHERE digimon_id=? AND field='level'", [did2]
        ).fetchone()
        assert row2["status"] == "no_level"
    finally:
        conn.close()


def test_level_raw_and_attribute_raw_come_from_selected_candidate(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        low = _rec("dapi", "1", "Agumon", level="Ultimate")
        low.level_raw = "Ultimate"
        low.attribute_raw = "Virus"
        high = _rec("official", "agumon", "Agumon", level="Rookie")
        high.level_raw = "Rookie"
        high.attribute_raw = "Vaccine"
        # reverse input order: low priority first, high priority second
        did = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[low, high]))
        conn.commit()
        row = conn.execute("SELECT level, level_raw, attribute, attribute_raw FROM digimon WHERE id=?", [did]).fetchone()
        assert row["level"] == "child" and row["level_raw"] == "Rookie"
        assert row["attribute"] == "vaccine" and row["attribute_raw"] == "Vaccine"
    finally:
        conn.close()


def test_names_provenance_hash_matches_actual_persisted_row(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        first = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1)
        did = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[first]))
        conn.commit()
        # second run provides only English; UPDATE COALESCE keeps existing zh/ja
        second = SourceDigimon(
            source="dapi", source_id="1",
            names=[SourceName("Agumon", "en", status="community", source="dapi")],
            extra={},
        )
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[second]))
        conn.commit()
        row = conn.execute("SELECT name_zh_cn, name_en, name_ja FROM digimon WHERE id=?", [did]).fetchone()
        expected = hashlib.sha256(json.dumps({
            "zh_cn": row["name_zh_cn"], "en": row["name_en"], "ja": row["name_ja"],
        }, default=str, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        prov = conn.execute(
            "SELECT value_hash FROM provenance WHERE entity_type='digimon' AND entity_id=? "
            "AND field='names'", [did]
        ).fetchone()
        assert prov["value_hash"] == expected
    finally:
        conn.close()


def test_source_last_updated_compares_timezone_aware_instants(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        a = _rec("dapi", "1", "Tzmon", extra={"source_last_updated": "2026-01-01T10:00:00+08:00"})
        b = _rec("wikimon", "Tzmon", "Tzmon", extra={"source_last_updated": "2026-01-01T03:00:00Z"})
        # 10:00+08:00 == 02:00Z, earlier than 03:00Z despite lexicographic ordering
        did = store.upsert_entity(MatchedEntity(canonical_slug="tzmon", records=[a, b]))
        conn.commit()
        val = conn.execute("SELECT source_last_updated FROM digimon WHERE id=?", [did]).fetchone()[0]
        assert val == "2026-01-01T03:00:00Z"
        assert CanonicalStore._source_last_updated(MatchedEntity(canonical_slug="x", records=[a])) == \
            "2026-01-01T10:00:00+08:00"
        fetch = _rec("dapi", "2", "F", extra={"fetch_date": "2026-02-01T00:00:00Z"})
        assert CanonicalStore._source_last_updated(MatchedEntity(canonical_slug="f", records=[fetch])) == \
            "2026-02-01T00:00:00Z"
        assert CanonicalStore._source_last_updated(MatchedEntity(canonical_slug="none", records=[_rec()])) is None
    finally:
        conn.close()


def test_profiles_cleaned_empty_does_not_overwrite_and_sources_are_per_language(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        official = _rec("official", "agumon", "Agumon", is_official=True)
        official.profile["en"] = "{{Infobox Digimon}}"
        official.profile["zh_cn"] = "官方中文简介"
        dapi = _rec("dapi", "1", "Agumon")
        dapi.profile["en"] = "Valid dapi English profile"
        dapi.profile["ja"] = "ダピの紹介"
        did = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[official, dapi]))
        conn.commit()
        row = conn.execute(
            "SELECT profile_zh_cn, profile_en, profile_ja, profile_source FROM digimon WHERE id=?", [did]
        ).fetchone()
        assert row["profile_zh_cn"] == "官方中文简介"
        assert row["profile_en"] == "Valid dapi English profile"
        assert row["profile_ja"] == "ダピの紹介"
        assert row["profile_source"] == "official"  # highest-priority language written
        prov = {r["field"]: r["source"] for r in conn.execute(
            "SELECT field, source FROM provenance WHERE entity_type='digimon' AND entity_id=? "
            "AND field LIKE 'profile_%'", [did]
        )}
        assert prov["profile_zh_cn"] == "official"
        assert prov["profile_en"] == "dapi"
        assert prov["profile_ja"] == "dapi"
        review = conn.execute(
            "SELECT COUNT(*) FROM manual_review_queue WHERE entity_id=? AND reason LIKE '%profile_en%'",
            [did],
        ).fetchone()[0]
        assert review >= 1
        # existing valid profile is not overwritten by a cleaned-empty high-priority profile
        only_empty = _rec("official", "agumon", "Agumon", is_official=True)
        only_empty.profile["en"] = "{{Infobox only}}"
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[only_empty]))
        conn.commit()
        assert conn.execute("SELECT profile_en FROM digimon WHERE id=?", [did]).fetchone()[0] == \
            "Valid dapi English profile"
    finally:
        conn.close()


def test_cache_index_rescans_when_signature_unchanged_but_indexed_file_deleted(tmp_path, monkeypatch):
    cache = tmp_path / "images"
    cache.mkdir()
    (cache / "digi_00001_aaaa.png").write_bytes(b"a")
    (cache / "digi_00001_bbbb.png").write_bytes(b"b")
    monkeypatch.setenv("DIGIDEX_IMAGES_DIR", str(cache))
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        fixed_sig = (1, 2, 3, 4)
        monkeypatch.setattr(store, "_cache_dir_signature", lambda root: fixed_sig)
        rec = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1)
        rec.image_url = "https://digi-api.com/a.png"
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        conn.commit()
        first = conn.execute(
            "SELECT local_path FROM digimon_image WHERE digimon_id=1 AND image_type='main_image'"
        ).fetchone()[0]
        assert first == "digi_00001_aaaa.png"
        (cache / "digi_00001_aaaa.png").unlink()  # directory signature artificially fixed
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        conn.commit()
        second = conn.execute(
            "SELECT local_path FROM digimon_image WHERE digimon_id=1 AND image_type='main_image'"
        ).fetchone()[0]
        assert second == "digi_00001_bbbb.png"
    finally:
        conn.close()


def test_conflict_with_choice_none_is_queued_for_review_and_review_upsert_exact(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        did = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[_rec()]))
        conn.commit()
        store._record_value_conflicts(
            "digimon", did, "level",
            [("child", "dapi", "1"), ("adult", "wikimon", "2")], None,
        )
        conn.commit()
        row = conn.execute(
            "SELECT review_status, resolution FROM data_conflict WHERE entity_id=? AND field='level'", [did]
        ).fetchone()
        assert row["review_status"] == "review" and row["resolution"] == "unresolved"
        assert conn.execute(
            "SELECT COUNT(*) FROM manual_review_queue WHERE entity_id=? AND reason LIKE '%level conflict%'", [did]
        ).fetchone()[0] == 1
        # duplicate enqueue with the same fingerprint is ignored without error
        store.queue_review("digimon", did, "dup", {"x": 1})
        store.queue_review("digimon", did, "dup", {"x": 1})
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM manual_review_queue WHERE entity_id=? AND reason='dup'", [did]
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_rebuild_fts_handles_all_table_combinations_and_rolls_back(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        rec = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1)
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        conn.commit()
        store.rebuild_fts()
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM digimon_fts").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM digimon_fts_trg").fetchone()[0] >= 1
        # main-only
        conn.execute("DROP TABLE digimon_fts_trg")
        store.rebuild_fts()
        assert conn.execute("SELECT COUNT(*) FROM digimon_fts").fetchone()[0] >= 1
        # trigram-only
        conn.execute(
            "CREATE VIRTUAL TABLE digimon_fts_trg USING fts5(canonical_slug, name_zh_cn, name_en, "
            "name_ja, name_romanized, name_en_dub, aliases, content='', tokenize='trigram')"
        )
        conn.execute("DROP TABLE digimon_fts")
        store.rebuild_fts()
        assert conn.execute("SELECT COUNT(*) FROM digimon_fts_trg").fetchone()[0] >= 1
        # neither: no-op
        conn.execute("DROP TABLE digimon_fts_trg")
        store.rebuild_fts()
        # recreate both, verify failure inside savepoint preserves previous index
        conn.execute(
            "CREATE VIRTUAL TABLE digimon_fts USING fts5(canonical_slug, name_zh_cn, name_en, "
            "name_ja, name_romanized, name_en_dub, aliases, content='')"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE digimon_fts_trg USING fts5(canonical_slug, name_zh_cn, name_en, "
            "name_ja, name_romanized, name_en_dub, aliases, content='', tokenize='trigram')"
        )
        store.rebuild_fts()
        conn.commit()
        before = conn.execute("SELECT COUNT(*) FROM digimon_fts").fetchone()[0]

        class FailingConn:
            def __init__(self, real): self._real = real
            def execute(self, sql, *a, **k): return self._real.execute(sql, *a, **k)
            def executemany(self, sql, params):
                if "digimon_fts_trg" in sql:
                    raise sqlite3.OperationalError("simulated fts failure")
                return self._real.executemany(sql, params)
            def __getattr__(self, name): return getattr(self._real, name)

        try:
            CanonicalStore(FailingConn(conn), run_id="r2").rebuild_fts()
            raise AssertionError("expected failure")
        except sqlite3.OperationalError:
            pass
        assert conn.execute("SELECT COUNT(*) FROM digimon_fts").fetchone()[0] == before
    finally:
        conn.close()
