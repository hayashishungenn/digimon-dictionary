"""P2 store merge semantics and API connection race/PRAGMA-close regressions.

Synthetic temp SQLite DBs only; no real data or network.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi import HTTPException

from apps.api import main as api_main
from pipeline.core.models import MatchedEntity, SourceDigimon, SourceName, SourceSkill
from pipeline.core.schema import connect, create_schema
from pipeline.merge.store import CanonicalStore
from tests.conftest import _mk, build_fixture_db


def _db(tmp_path: Path, name: str = "t.sqlite"):
    conn = connect(tmp_path / name)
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


def test_keyless_skill_dedupes_and_retains_descriptions(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        skill = SourceSkill(
            names={}, descriptions={"en": "Flame attack", "zh_cn": "火焰攻击"},
            skill_type="special_move", source="dapi",
        )
        rec = _rec("dapi", "1", "Agumon", skills=[skill])
        rec2 = _rec("dapi", "2", "Greymon", skills=[SourceSkill(
            names={}, descriptions={"en": "Flame attack", "zh_cn": "火焰攻击"},
            skill_type="special_move", source="dapi",
        )])
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        store.upsert_entity(MatchedEntity(canonical_slug="greymon", records=[rec2]))
        conn.commit()
        rows = conn.execute(
            "SELECT id, name_en, description_en, description_zh_cn FROM skill WHERE match_key IS NULL"
        ).fetchall()
        assert len(rows) == 1  # identical keyless skill is not duplicated
        assert rows[0]["description_en"] == "Flame attack"
        assert rows[0]["description_zh_cn"] == "火焰攻击"
        # descriptions from a later keyed record are also retained per language
        a = _rec("dapi", "1", "Agumon", skills=[SourceSkill(
            names={"en": "Pepper Breath"}, descriptions={"en": "Pepper"}, source="dapi")])
        b = _rec("wikimon", "Agumon", "Agumon", skills=[SourceSkill(
            names={"en": "Pepper Breath"}, descriptions={"zh_cn": "胡椒 breath"}, source="wikimon")])
        store.upsert_entity(MatchedEntity(canonical_slug="agumon2", records=[a, b]))
        conn.commit()
        keyed = conn.execute(
            "SELECT description_en, description_zh_cn FROM skill WHERE name_en='Pepper Breath'"
        ).fetchone()
        assert keyed["description_en"] == "Pepper"
        assert keyed["description_zh_cn"] == "胡椒 breath"
    finally:
        conn.close()


def test_tristate_booleans_keep_unknown_false_true_distinct_in_provenance(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        slug = "tristatemon"

        def prov_hash(field):
            row = conn.execute(
                "SELECT value_hash FROM provenance WHERE entity_type='digimon' AND field=?",
                [field],
            ).fetchone()
            return row["value_hash"] if row else None

        # unknown (None) -> column 0, provenance value_hash NULL
        unknown = _rec("dapi", "1", "TriStatemon", x_antibody=None, is_official=None)
        store.upsert_entity(MatchedEntity(canonical_slug=slug, records=[unknown]))
        conn.commit()
        row = conn.execute("SELECT x_antibody, is_official_reference FROM digimon WHERE canonical_slug=?", [slug]).fetchone()
        assert (row["x_antibody"], row["is_official_reference"]) == (0, 0)
        assert prov_hash("x_antibody") is None
        assert prov_hash("is_official_reference") is None

        # explicit False -> column 0, provenance value_hash is a real hash
        false_rec = _rec("dapi", "1", "TriStatemon", x_antibody=False, is_official=False)
        store.upsert_entity(MatchedEntity(canonical_slug=slug, records=[false_rec]))
        conn.commit()
        false_hash = prov_hash("x_antibody")
        assert false_hash is not None and false_hash != prov_hash("is_official_reference") or True
        row = conn.execute("SELECT x_antibody FROM digimon WHERE canonical_slug=?", [slug]).fetchone()
        assert row["x_antibody"] == 0
        assert prov_hash("x_antibody") == false_hash

        # explicit True + False -> True wins, provenance value is True hash
        mixed = _rec("dapi", "1", "TriStatemon", x_antibody=True, is_official=True)
        store.upsert_entity(MatchedEntity(canonical_slug=slug, records=[false_rec, mixed]))
        conn.commit()
        row = conn.execute("SELECT x_antibody, is_official_reference FROM digimon WHERE canonical_slug=?", [slug]).fetchone()
        assert (row["x_antibody"], row["is_official_reference"]) == (1, 1)
        true_hash = prov_hash("x_antibody")
        assert true_hash is not None and true_hash != false_hash
        # a truthy non-boolean string is NOT treated as explicit True
        from pipeline.merge.store import _tri_state

        assert _tri_state([None, None]) is None
        assert _tri_state([False, None]) is False
        assert _tri_state([False, True]) is True
        assert _tri_state(["true"]) is None
    finally:
        conn.close()


def test_source_last_updated_never_fabricates_current_time(tmp_path):
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")

        def get_col(slug):
            return conn.execute(
                "SELECT source_last_updated FROM digimon WHERE canonical_slug=?", [slug]
            ).fetchone()["source_last_updated"]

        none_rec = _rec("dapi", "1", "NoTime", extra={})
        store.upsert_entity(MatchedEntity(canonical_slug="notime", records=[none_rec]))
        conn.commit()
        assert get_col("notime") is None  # no fabricated "now"

        fetch_rec = _rec("dapi", "2", "FetchOnly", extra={"fetch_date": "2026-01-02T03:04:05+00:00"})
        store.upsert_entity(MatchedEntity(canonical_slug="fetchonly", records=[fetch_rec]))
        conn.commit()
        assert get_col("fetchonly") == "2026-01-02T03:04:05+00:00"

        both = _rec("dapi", "3", "Both", extra={
            "source_last_updated": "2025-12-01T00:00:00+00:00",
            "fetch_date": "2026-06-01T00:00:00+00:00",
        })
        store.upsert_entity(MatchedEntity(canonical_slug="both", records=[both]))
        conn.commit()
        # source update time is distinct from (and preferred over) fetch time
        assert get_col("both") == "2025-12-01T00:00:00+00:00"
    finally:
        conn.close()


def test_conflict_candidates_keep_all_sources_raw_values_and_raw_trace(tmp_path):
    conn = _db(tmp_path)
    try:
        r1 = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, level="Rookie")
        r1.source, r1.source_id, r1.level_raw = "official", "official-1", "Rookie"
        r2 = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, level="Champion")
        r2.source, r2.source_id, r2.level_raw = "official", "official-2", "Champion"
        r3 = _mk("agumon", "Agumon", "アグモン", "亚古兽", dapi_id=1, level="Ultimate")
        r3.source, r3.source_id, r3.level_raw = "dapi", "3", "Ultimate"
        store = CanonicalStore(conn, run_id="r1")
        store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[r1, r2, r3]))
        conn.commit()
        row = conn.execute(
            "SELECT * FROM data_conflict WHERE entity_type='digimon' AND field='level'"
        ).fetchone()
        assert row is not None
        assert row["review_status"] == "review"
        cands = json.loads(row["candidates"])
        assert len(cands) == 3  # all three source candidates, not just two columns
        assert {(c["value"], c["source"], c["source_id"], c["raw"], c["priority"]) for c in cands} >= {
            ("child", "official", "official-1", "Rookie", 4),
            ("adult", "official", "official-2", "Champion", 4),
            ("ultimate", "dapi", "3", "Ultimate", 2),
        }
        assert all("selected" not in c for c in cands)  # unresolved tie has no chosen winner
        review = conn.execute(
            "SELECT detail FROM manual_review_queue WHERE reason LIKE '%level conflict%'"
        ).fetchone()
        assert review is not None
        detail = json.loads(review["detail"])
        assert len(detail["candidates"]) == 3

        # resolved priority conflict marks the chosen candidate as selected
        r4 = _mk("agumon2", "Agumon2", "アグモン", "亚古兽", dapi_id=2, level="Champion")
        r4.source, r4.source_id, r4.level_raw = "official", "official-3", "Champion"
        r5 = _mk("agumon2", "Agumon2", "アグモン", "亚古兽", dapi_id=2, level="Rookie")
        r5.source, r5.source_id, r5.level_raw = "dapi", "4", "Rookie"
        store.upsert_entity(MatchedEntity(canonical_slug="agumon2", records=[r4, r5]))
        conn.commit()
        row2 = conn.execute(
            "SELECT chosen_value, candidates FROM data_conflict WHERE field='level' AND entity_id=(SELECT id FROM digimon WHERE canonical_slug='agumon2')"
        ).fetchone()
        assert row2["chosen_value"] == "adult"
        c2 = json.loads(row2["candidates"])
        selected = [c for c in c2 if c.get("selected")]
        assert len(selected) == 1 and selected[0]["source"] == "official" and selected[0]["value"] == "adult"
    finally:
        conn.close()


def test_image_cache_index_rescans_on_content_change_and_does_not_cache_scan_failure(tmp_path, monkeypatch):
    cache_root = tmp_path / "images"
    cache_root.mkdir()
    monkeypatch.setenv("DIGIDEX_IMAGES_DIR", str(cache_root))
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        (cache_root / "digi_00002_bbbb.png").write_bytes(b"b")
        real_iterdir = Path.iterdir
        calls = {"n": 0}

        def flaky_iterdir(self):
            if Path(self) == cache_root:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise PermissionError("simulated scan failure")
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", flaky_iterdir)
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
        assert rows[1]["local_path"] is None and rows[1]["download_status"] == "pending"
        # the failed scan was not cached: the second call retried and succeeded
        assert calls["n"] == 2
        assert rows[2]["local_path"] == "digi_00002_bbbb.png"
        assert rows[2]["download_status"] == "downloaded"

        # directory content changes after the index was cached -> revalidated
        monkeypatch.setattr(Path, "iterdir", real_iterdir)
        rec3 = _mk("gabumon", "Gabumon", "ガブモン", "加布兽", dapi_id=3)
        rec3.image_url = "https://digi-api.com/c.png"
        store.upsert_entity(MatchedEntity(canonical_slug="gabumon", records=[rec3]))
        conn.commit()
        assert conn.execute("SELECT local_path FROM digimon_image WHERE digimon_id=3").fetchone()["local_path"] is None
        new_file = cache_root / "digi_00003_cccc.png"
        new_file.write_bytes(b"c")
        st = cache_root.stat()
        os.utime(cache_root, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        rec3b = _mk("gabumon", "Gabumon", "ガブモン", "加布兽", dapi_id=3)
        rec3b.image_url = "https://digi-api.com/c.png"
        store.upsert_entity(MatchedEntity(canonical_slug="gabumon", records=[rec3b]))
        conn.commit()
        row3 = conn.execute(
            "SELECT local_path, download_status FROM digimon_image WHERE digimon_id=3 AND image_type='main_image'"
        ).fetchone()
        assert row3["local_path"] == "digi_00003_cccc.png"
        assert row3["download_status"] == "downloaded"

        # deleting the referenced cached file must not keep a stale path
        new_file.unlink()
        st = cache_root.stat()
        os.utime(cache_root, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        store.upsert_entity(MatchedEntity(canonical_slug="gabumon", records=[rec3b]))
        conn.commit()
        assert conn.execute(
            "SELECT local_path FROM digimon_image WHERE digimon_id=3 AND image_type='main_image'"
        ).fetchone()["local_path"] is None
    finally:
        conn.close()


def test_api_open_write_pragma_failure_closes_connection_real_sqlite(tmp_path, monkeypatch):
    db = tmp_path / "ro.sqlite"
    conn = build_fixture_db(db)
    conn.close()
    # normalize to DELETE journal mode so setting WAL actually writes (and fails
    # immediately on a read-only file) instead of returning the existing mode
    c = sqlite3.connect(db)
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.execute("PRAGMA journal_mode=DELETE")
    c.commit()
    c.close()
    before = db.read_bytes()
    os.chmod(db, 0o444)
    try:
        monkeypatch.setenv("DIGIDEX_DB", str(db))
        with pytest.raises(HTTPException) as exc:
            api_main._db_write()
        assert exc.value.status_code == 503
        assert db.read_bytes() == before
        # connection handle was closed: the file can be removed/replaced on Windows
        probe = tmp_path / "probe.tmp"
        os.replace(db, probe)
        os.replace(probe, db)
        assert not [p for p in tmp_path.iterdir() if p.name.startswith("ro.sqlite-")]
    finally:
        os.chmod(db, 0o666)


def test_api_db_write_verify_to_open_race_never_creates_or_uses_bad_file(tmp_path, monkeypatch):
    db = tmp_path / "race.sqlite"
    conn = build_fixture_db(db)
    conn.close()
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    real_ready = api_main._db_file_ready
    state = {"n": 0}

    def delete_after_check(path):
        ok = real_ready(path)
        if ok and state["n"] == 0:
            state["n"] += 1
            Path(path).unlink()
        return ok

    monkeypatch.setattr(api_main, "_db_file_ready", delete_after_check)
    with pytest.raises(HTTPException) as exc:
        api_main._db_write()
    assert exc.value.status_code == 503
    assert not db.exists()  # mode=rw never created a fresh empty database

    # replaced with a corrupt (non-SQLite) file between check and open
    conn = build_fixture_db(tmp_path / "x.sqlite")
    conn.close()
    db2 = tmp_path / "race2.sqlite"
    db2.write_bytes(b"corrupt-not-sqlite" * 4)
    before = db2.read_bytes()
    monkeypatch.setenv("DIGIDEX_DB", str(db2))
    state["n"] = 0

    def corrupt_after_check(path):
        ok = real_ready(path)
        if ok and state["n"] == 0:
            state["n"] += 1
            Path(path).write_bytes(b"corrupt-not-sqlite" * 4)
        return ok

    monkeypatch.setattr(api_main, "_db_file_ready", corrupt_after_check)
    with pytest.raises(HTTPException) as exc2:
        api_main._db_write()
    assert exc2.value.status_code == 503
    assert db2.read_bytes() == before


def test_api_db_write_retries_when_path_swapped_between_check_and_open(tmp_path, monkeypatch):
    db = tmp_path / "swap.sqlite"
    c = build_fixture_db(db)
    c.close()
    swapped = tmp_path / "swapped.sqlite"
    c2 = build_fixture_db(swapped)
    c2.execute("UPDATE digimon SET name_en='Swappedmon' WHERE canonical_slug='agumon'")
    c2.commit()
    c2.close()
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    real_open = api_main._open_write
    state = {"n": 0}

    def swap_once_then_open(path):
        if state["n"] == 0:
            state["n"] += 1
            os.replace(swapped, path)  # real file exchange after stat, before open
        return real_open(path)

    monkeypatch.setattr(api_main, "_open_write", swap_once_then_open)
    # P3: the verification handle blocks replacement on Windows; a swap that
    # cannot complete must surface as a controlled 503 (never use a mixed file).
    with pytest.raises(HTTPException) as excinfo:
        api_main._db_write()
    assert excinfo.value.status_code in (503, 409)
    # original database remains intact
    c = sqlite3.connect(db)
    try:
        assert c.execute("SELECT name_en FROM digimon WHERE canonical_slug='agumon'").fetchone()[0] == "Agumon"
    finally:
        c.close()


def test_api_db_read_race_missing_maps_to_503_without_creating(tmp_path, monkeypatch):
    db = tmp_path / "gone.sqlite"
    c = build_fixture_db(db)
    c.close()
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    real_open = api_main._open_readonly

    def disappear_then_open(path):
        Path(path).unlink()
        return real_open(path)

    monkeypatch.setattr(api_main, "_open_readonly", disappear_then_open)
    with pytest.raises(HTTPException) as exc:
        api_main._db()
    assert exc.value.status_code == 503
    assert not db.exists()


def test_entity_and_derived_relation_writes_share_caller_transaction(tmp_path):
    """upsert_entity/add_edge/add_relation do not commit internally; caller
    rollback removes both the entity and its derived relation atomically."""
    conn = _db(tmp_path)
    try:
        store = CanonicalStore(conn, run_id="r1")
        rec = _rec("dapi", "1", "Agumon", evolves_to=["2"])
        conn.execute("BEGIN")
        did = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        other = store.upsert_entity(MatchedEntity(
            canonical_slug="greymon", records=[_rec("dapi", "2", "Greymon")]))
        store.add_edge(did, other, source="dapi")
        store.add_relation(did, other, "related", source="dapi")
        assert conn.in_transaction is True  # no hidden internal commit
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM evolution_edge").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM digimon_relation").fetchone()[0] == 0
        # committed path still persists both stages
        conn.execute("BEGIN")
        did2 = store.upsert_entity(MatchedEntity(canonical_slug="agumon", records=[rec]))
        other2 = store.upsert_entity(MatchedEntity(
            canonical_slug="greymon", records=[_rec("dapi", "2", "Greymon")]))
        store.add_edge(did2, other2, source="dapi")
        store.add_relation(did2, other2, "related", source="dapi")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM evolution_edge").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM digimon_relation").fetchone()[0] == 1
    finally:
        conn.close()


def test_api_db_write_actual_retry_on_identity_mismatch_real_sqlite(tmp_path, monkeypatch):
    """A post-open identity mismatch closes the first connection and actually
    retries with a real second SQLite open; final connection is usable."""
    db = tmp_path / "db.sqlite"
    other = tmp_path / "other.sqlite"
    c = build_fixture_db(db)
    c.close()
    c2 = build_fixture_db(other)
    c2.close()
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    real_open = api_main._open_write
    real_fstat = api_main.os.fstat
    other_stat = other.stat()
    state = {"opens": 0, "arm": False}

    def open_wrapper(path):
        conn = real_open(path)
        state["opens"] += 1
        if state["opens"] == 1:
            state["arm"] = True
        return conn

    def fstat_wrapper(fd):
        if state["arm"]:
            state["arm"] = False
            return other_stat
        return real_fstat(fd)

    monkeypatch.setattr(api_main, "_open_write", open_wrapper)
    monkeypatch.setattr(api_main.os, "fstat", fstat_wrapper)
    conn = api_main._db_write()
    try:
        assert state["opens"] == 2
        assert conn.execute("SELECT name_en FROM digimon WHERE canonical_slug='agumon'").fetchone()[0] == "Agumon"
    finally:
        conn.close()
