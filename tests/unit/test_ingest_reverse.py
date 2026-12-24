"""Unit tests for reverse-game data ingestion (scripts.ingest_reverse)."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from pipeline.core.schema import connect, create_schema
from scripts.ingest_reverse import ingest, norm_name


def _mk_db(tmp_path: Path):
    conn = connect(tmp_path / "t.sqlite")
    create_schema(conn)
    conn.executemany(
        "INSERT INTO digimon(id, canonical_slug, name_zh_cn, name_en, name_ja, name_zh_tw) "
        "VALUES(?,?,?,?,?,?)",
        [
            (1, "agumon", "亚古兽", "Agumon", "アグモン", None),
            (2, "greymon", "暴龙兽", "Greymon", "グレイモン", None),
            (3, "koromon", "滚球兽", "Koromon", "コロモン", None),
        ],
    )
    # ambiguous name: two canonical entities share one alias
    conn.execute("INSERT INTO digimon_alias(digimon_id, alias, language, alias_type) VALUES(1,'Ambimon','en','official')")
    conn.execute("INSERT INTO digimon_alias(digimon_id, alias, language, alias_type) VALUES(2,'Ambimon','en','official')")
    conn.commit()
    return conn


def _write(path: Path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _mk_library(base: Path) -> Path:
    lib = base / "lib"
    # ReArise entity table + skill table + link table
    _write(
        lib / "表/01_ReArise/Entity_DigimonMaster.csv",
        ["digimon_id", "name_zh_tw", "name_en", "name_ko", "attack_type", "model_asset"],
        [
            ["100", "亞古獸", "Agumon", "아구몬", "1", "m/agumon"],
            ["200", "暴龍獸", "Greymon", "그레이몬", "2", "m/greymon"],
            ["300", "未知獸", "Unknownmon", "미지몬", "1", "m/x"],
            ["400", "Ambimon", "", "", "1", "m/amb"],
        ],
    )
    _write(
        lib / "表/01_ReArise/Entity_SkillMaster.csv",
        ["skill_id", "name_zh_tw", "name_en", "description", "level"],
        [
            ["1", "普通攻擊", "Normal Attack", "普通攻击描述", "1"],
            ["1", "普通攻擊", "Normal Attack", "普通攻击描述", "2"],
            ["2", "火焰彈", "Pepper Breath", "火焰描述", "1"],
        ],
    )
    _write(
        lib / "表/01_ReArise/Entity_DigimonSkillMaster.csv",
        ["digimon_id", "order_id", "skill_id"],
        [["100", "0", "1"], ["100", "1", "2"], ["200", "0", "2"]],
    )
    # src112 entity table
    _write(
        lib / "表/02_源码1.12/CSVPet_entities_921.csv",
        ["id", "Name", "BaseId", "InitHP"],
        [["2000101", "亚古兽", "2000101", "120"], ["3000101", "暴龙兽", "3000101", "200"]],
    )
    # unify edges file
    _write(
        lib / "进化链/evolution_edges_all.csv",
        ["game", "edge_kind", "from_id", "from_name", "to_id", "to_name", "extra1", "extra2", "source"],
        [
            ["ReArise", "evolve", "100", "", "200", "", "stage=2", "level=1", "Entity_EvolveMaster.csv"],
            ["ReArise", "childhood", "100", "", "200", "", "evolve_time=43200", "bit=10000", "Entity_ChildhoodEvolveMaster.csv"],
            ["源码1.12", "evolve", "2000101", "亚古兽", "3000101", "暴龙兽", "star_step=", "items=[]", "CSVPetEvolve"],
        ],
    )
    return lib


def test_norm_name():
    assert norm_name("  Ａｇｕｍｏｎ ") == "agumon"  # NFKC full-width -> ascii
    assert norm_name("亚古兽") == "亚古兽"


def test_ingest_matches_stats_skills_edges_and_review(tmp_path):
    conn = _mk_db(tmp_path)
    lib = _mk_library(tmp_path)
    rep = tmp_path / "reports"
    s = ingest(conn, lib, reports_dir=rep)

    ra = s["games"]["rearise-99.9.0"]
    assert ra["entities"] == 4
    assert ra["matched"] == 2  # agumon, greymon
    assert ra["ambiguous"] == 1  # Ambimon
    assert ra["unmatched"] == 1  # Unknownmon
    assert ra["stats_rows"] == 2
    # skills: linked (agumon: skill1, skill2; greymon: skill2) + unlinked none
    assert ra["skills"] == 3
    # edges: 2 ReArise evolve/childhood + 1 src112 evolve
    assert ra["edges_added"] == 2

    # game names differing from canonical are stored as sourced game_translation aliases
    aliases = conn.execute(
        "SELECT alias, language, alias_type, source, verified FROM digimon_alias WHERE digimon_id=1"
    ).fetchall()
    rev = {(r["alias"], r["language"]) for r in aliases if r["alias_type"] == "game_translation"}
    assert ("亞古獸", "zh_tw") in rev and ("아구몬", "ko") in rev
    assert all(r["verified"] == 0 and r["source"] == "reverse-games:rearise-99.9.0"
               for r in aliases if r["alias_type"] == "game_translation")

    # canonical digimon untouched
    row = conn.execute("SELECT name_zh_cn, name_en FROM digimon WHERE id=1").fetchone()
    assert row["name_zh_cn"] == "亚古兽" and row["name_en"] == "Agumon"

    # stats row preserves the full raw entity row (extras JSON)
    st = conn.execute("SELECT extras, source FROM game_digimon_stats WHERE digimon_id=1").fetchone()
    extras = json.loads(st["extras"])
    assert extras["variants"][0]["digimon_id"] == "100"
    assert st["source"] == "reverse-games:rearise-99.9.0"

    # skill linked to canonical digimon
    names = {(r["name"], r["digimon_id"]) for r in conn.execute("SELECT name, digimon_id FROM game_skill")}
    assert ("火焰彈", 1) in names and ("火焰彈", 2) in names and ("普通攻擊", 1) in names

    # edges tagged with reverse source, confidence medium, not primary.
    # src112's 1->2 normal edge duplicates ReArise's: no duplicate row is added;
    # the corroboration is recorded in provenance instead.
    edges = conn.execute(
        "SELECT id, evolution_type, source, confidence, is_primary_line, condition FROM evolution_edge ORDER BY id"
    ).fetchall()
    assert len(edges) == 2
    assert edges[0]["evolution_type"] == "normal"
    assert edges[0]["source"] == "reverse-games:rearise-99.9.0"
    assert edges[0]["confidence"] == "medium" and edges[0]["is_primary_line"] == 0
    assert edges[1]["evolution_type"] == "game_specific"
    assert s["games"]["src112-1.12"]["edges_confirmed"] == 1
    prov = conn.execute(
        "SELECT entity_id FROM provenance WHERE entity_type='evolution_edge' "
        "AND source='reverse-games:src112-1.12'"
    ).fetchall()
    assert len(prov) == 1 and prov[0]["entity_id"] == edges[0]["id"]

    # unmatched/ambiguous queued; duplicate fingerprint avoided on re-run
    q = conn.execute("SELECT reason, detail FROM manual_review_queue WHERE entity_type='reverse_game_entity'").fetchall()
    assert len(q) == 2
    assert any("ambiguous" in r["reason"] for r in q) and any("unmatched" in r["reason"] for r in q)
    # full report csv written
    unmatched_csv = rep / "reverse-unmatched-rearise-99.9.0.csv"
    assert unmatched_csv.exists()
    assert len(list(csv.DictReader(open(unmatched_csv, encoding="utf-8")))) == 2

    # idempotent re-run: same counts and no duplicates
    s2 = ingest(conn, lib, reports_dir=rep)
    assert s2["games"]["rearise-99.9.0"]["skills"] == 3
    assert s2["games"]["rearise-99.9.0"]["edges_added"] == 0  # already present (INSERT OR IGNORE)
    assert s2["games"]["rearise-99.9.0"]["aliases_added"] == 0
    assert conn.execute("SELECT COUNT(*) FROM game_skill").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM evolution_edge").fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM manual_review_queue WHERE entity_type='reverse_game_entity'"
    ).fetchone()[0] == 2
    # stats upsert stays one row per (game, digimon)
    assert conn.execute("SELECT COUNT(*) FROM game_digimon_stats").fetchone()[0] == 4  # 2 rearise + 2 src112
    conn.close()


def test_dry_run_rolls_back(tmp_path):
    conn = _mk_db(tmp_path)
    lib = _mk_library(tmp_path)
    ingest(conn, lib, dry_run=True, reports_dir=tmp_path / "r")
    assert conn.execute("SELECT COUNT(*) FROM game").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM game_digimon_stats").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM evolution_edge").fetchone()[0] == 0
    conn.close()


def test_main_refreshes_manifest_and_quality_report(tmp_path):
    """D2: the CLI re-validates the mutated DB and refreshes the publish
    manifest hashes so the publish gate keeps describing the live DB."""
    import hashlib

    from pipeline.core.manifest import (
        build_manifest,
        manifest_path_for,
        read_manifest,
        write_manifest,
    )
    from pipeline.core.schema import SCHEMA_VERSION
    from scripts import ingest_reverse

    db = tmp_path / "t.sqlite"
    conn = _mk_db(tmp_path)
    conn.close()
    lib = _mk_library(tmp_path)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    mpath = manifest_path_for(db)
    write_manifest(
        build_manifest(
            run_id="sync-r", snapshot_date="2026-12-23", sources=["dapi"],
            db_sha256=before, report_sha256="old", schema_version=SCHEMA_VERSION,
            image_stage="skipped", is_incremental_baseline=True, state_committed=True,
        ),
        mpath,
    )
    reports = tmp_path / "reports"
    assert ingest_reverse.main(["--db", str(db), "--library", str(lib)]) == 0
    after = hashlib.sha256(db.read_bytes()).hexdigest()
    assert after != before
    report_path = reports / "data-quality.json"
    assert report_path.exists()
    report = json.loads(report_path.read_text("utf-8"))
    assert report["db_sha256"] == after
    manifest = read_manifest(mpath)
    assert manifest["database_sha256"] == after
    assert manifest["report_sha256"] == hashlib.sha256(report_path.read_bytes()).hexdigest()
    assert manifest["run_id"] == "sync-r"  # publish identity is preserved


def test_rearise_skill_descriptions_are_imported(tmp_path):
    """P0: the ReArise skills config used `desc_col` while the reader only read
    `desc_cols`, silently dropping all 2004 descriptions."""
    conn = _mk_db(tmp_path)
    lib = _mk_library(tmp_path)
    ingest(conn, lib, reports_dir=tmp_path / "r")
    rows = {
        r["name"]: r["description"]
        for r in conn.execute(
            "SELECT name, description FROM game_skill WHERE source='reverse-games:rearise-99.9.0'"
        )
    }
    assert rows["火焰彈"] == "火焰描述"
    assert rows["普通攻擊"] == "普通攻击描述"
    conn.close()


def test_dry_run_writes_no_report_files(tmp_path):
    conn = _mk_db(tmp_path)
    lib = _mk_library(tmp_path)
    rep = tmp_path / "dry-reports"
    ingest(conn, lib, dry_run=True, reports_dir=rep)
    assert not rep.exists()
    assert conn.execute("SELECT COUNT(*) FROM game_digimon_stats").fetchone()[0] == 0
    conn.close()


def test_rerun_removes_stale_rows_owned_by_the_source(tmp_path):
    """P1: re-running after the source CSV drops a row must remove the old
    stats/edge/provenance rows owned by that game (replace semantics)."""
    conn = _mk_db(tmp_path)
    lib = _mk_library(tmp_path)
    rep = tmp_path / "r"
    ingest(conn, lib, reports_dir=rep)
    assert conn.execute(
        "SELECT COUNT(*) FROM game_digimon_stats WHERE digimon_id=2 AND source='reverse-games:rearise-99.9.0'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM evolution_edge WHERE source='reverse-games:rearise-99.9.0'"
    ).fetchone()[0] == 2

    # drop greymon from ReArise entities and all ReArise edges from the source
    _write(
        lib / "表/01_ReArise/Entity_DigimonMaster.csv",
        ["digimon_id", "name_zh_tw", "name_en", "name_ko", "attack_type", "model_asset"],
        [
            ["100", "亞古獸", "Agumon", "아구몬", "1", "m/agumon"],
            ["300", "未知獸", "Unknownmon", "미지몬", "1", "m/x"],
            ["400", "Ambimon", "", "", "1", "m/amb"],
        ],
    )
    _write(
        lib / "进化链/evolution_edges_all.csv",
        ["game", "edge_kind", "from_id", "from_name", "to_id", "to_name", "extra1", "extra2", "source"],
        [["源码1.12", "evolve", "2000101", "亚古兽", "3000101", "暴龙兽", "star_step=", "items=[]", "CSVPetEvolve"]],
    )
    s2 = ingest(conn, lib, reports_dir=rep)
    assert conn.execute(
        "SELECT COUNT(*) FROM game_digimon_stats WHERE digimon_id=2 AND source='reverse-games:rearise-99.9.0'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM provenance WHERE entity_type='game_digimon_stats' AND source='reverse-games:rearise-99.9.0' "
        "AND entity_id NOT IN (SELECT id FROM game_digimon_stats)"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM evolution_edge WHERE source='reverse-games:rearise-99.9.0'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM provenance WHERE source='reverse-games:rearise-99.9.0' "
        "AND entity_type='evolution_edge'"
    ).fetchone()[0] == 0
    # the corroborating source no longer has an orphan provenance row
    assert conn.execute(
        "SELECT COUNT(*) FROM provenance WHERE source LIKE 'reverse-games:%' "
        "AND entity_type='evolution_edge' AND entity_id NOT IN (SELECT id FROM evolution_edge)"
    ).fetchone()[0] == 0
    # src112's edge was only a corroboration of the ReArise row, so no owned row remains
    assert conn.execute("SELECT COUNT(*) FROM evolution_edge").fetchone()[0] == 0
    assert s2["games"]["rearise-99.9.0"]["stats_rows"] == 1
    conn.close()
