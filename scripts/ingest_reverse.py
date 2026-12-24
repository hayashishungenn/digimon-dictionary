"""ingest-reverse: merge reverse-engineered game data into the DigiDex database.

Scope (per docs/product-spec.md §10/§17 and AGENTS.md non-negotiables):
- game-specific material goes ONLY into game-scoped tables:
  ``game``, ``game_digimon_stats``, ``game_skill`` plus source-tagged
  ``evolution_edge`` rows (source = ``reverse-games:<game-short>``,
  confidence = medium, is_primary_line = 0). Canonical world-view fields on
  ``digimon`` (names, level, attribute, types, profiles) are NEVER modified.
- entity matching is exact-only: NFKC + casefold + whitespace-collapsed name
  equality against canonical names and aliases. No fuzzy matching. A name
  that maps to several canonical entities is ambiguous → manual review.
- unmatched/ambiguous entities are queued in ``manual_review_queue`` (bounded
  per game; full lists are written to data/reports/reverse-unmatched-*.csv).
- idempotent: re-running replaces the rows this source owns
  (stats/game_skill/edges/provenance for that game) and leaves everything else
  alone.

Inputs: the pokedex candidate library produced under ``reverse/`` (default
``reverse/图鉴候选库``).

Usage:
    uv run python scripts/ingest_reverse.py [--db data/digidex.sqlite]
                                           [--library reverse/图鉴候选库]
                                           [--dry-run]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from pipeline.core.config import DB_PATH, REPORTS_DIR, ROOT
from pipeline.core.schema import connect

LIBRARY_DEFAULT = ROOT / "reverse" / "图鉴候选库"
SOURCE_PREFIX = "reverse-games"

# ---------------------------------------------------------------------------
# Name normalization / exact lookup
# ---------------------------------------------------------------------------
_WS = re.compile(r"\s+")


def norm_name(s: str | None) -> str:
    if not s:
        return ""
    return _WS.sub(" ", unicodedata.normalize("NFKC", str(s))).strip().casefold()


def build_lookup(conn: sqlite3.Connection) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """Exact-name indexes: (canonical-column names, alias-only names) -> id sets.

    Canonical columns (name_zh_cn/name_zh_tw/name_en/name_ja/name_romanized)
    are checked first; alias-only entries (e.g. a variant that lists the base
    digimon's name as an alias) are a fallback and never shadow a column name.
    """
    cols_idx: dict[str, set[int]] = defaultdict(set)
    alias_idx: dict[str, set[int]] = defaultdict(set)
    cols = ("name_zh_cn", "name_zh_tw", "name_en", "name_ja", "name_romanized")
    for r in conn.execute(f"SELECT id, {', '.join(cols)} FROM digimon"):
        for c in cols:
            k = norm_name(r[c])
            if k:
                cols_idx[k].add(r["id"])
    for r in conn.execute("SELECT digimon_id, alias FROM digimon_alias"):
        k = norm_name(r["alias"])
        if k:
            alias_idx[k].add(r["digimon_id"])
    return cols_idx, alias_idx


def match_names(lookups, names) -> tuple[int | None, str, list[int]]:
    """Return (canonical_id | None, status, candidate_ids).

    status ∈ matched | ambiguous | unmatched. Names are tried in order: the
    first name that resolves to exactly one canonical entity matches. A name
    that resolves to several entities does not stop the search — another
    language name of the same record may still be unique (e.g. a shared
    zh_tw name but a unique en name). Ambiguous only when no name was unique
    and at least one was ambiguous. Canonical-column lookups are consulted
    first; alias-only matches are a fallback.
    """
    cols_idx, alias_idx = lookups
    for idx in (cols_idx, alias_idx):
        ambiguous: set[int] = set()
        for value, _lang in names:
            k = norm_name(value)
            if not k:
                continue
            ids = idx.get(k)
            if not ids:
                continue
            if len(ids) == 1:
                return next(iter(ids)), "matched", sorted(ids)
            ambiguous |= ids
        if ambiguous:
            return None, "ambiguous", sorted(ambiguous)
    return None, "unmatched", []


# ---------------------------------------------------------------------------
# Game specifications: where each game's reverse tables live in the library
# ---------------------------------------------------------------------------
# Entity tables: path relative to library root, id column, name columns
# [(column, language)], optional "no_header" reader info, optional "skip" callable.
GAMES = [
    {
        "short": "rearise-99.9.0", "name": "Digimon ReArise", "platform": "Android / iOS",
        "notes": "Bandai Namco; Unity 2018.4.11f1 IL2CPP; reverse-extracted Entity_*Master tables",
        "entities": {"path": "表/01_ReArise/Entity_DigimonMaster.csv", "id_col": "digimon_id",
                     "names": [("name_zh_tw", "zh_tw"), ("name_en", "en"), ("name_ko", "ko")]},
        "skills": {"path": "表/01_ReArise/Entity_SkillMaster.csv", "id_col": "skill_id",
                   "name_cols": ["name_zh_tw", "name_en", "name_ko"],
                   "desc_cols": ["description"],
                   "links": "表/01_ReArise/Entity_DigimonSkillMaster.csv",
                   "link_digimon": "digimon_id", "link_skill": "skill_id"},
    },
    {
        "short": "src112-1.12", "name": "数码宝贝源码", "platform": "Android",
        "notes": "Unity 2019.4.15f1c1 IL2CPP + YooAsset; 339 Lua config tables",
        "entities": {"path": "表/02_源码1.12/CSVPet_entities_921.csv", "id_col": "id",
                     "names": [("Name", "zh_cn")]},
        "skills": {"path": "表/02_源码1.12/CSVSkillBase.csv", "name_cols": ["Name"],
                   "desc_cols": ["Describe", "SkillDescribe", "效果Describe", "NewDescribe"]},
    },
    {
        "short": "guopan-1.3.0.51629", "name": "数码大冒险", "platform": "Android",
        "notes": "com.tianji.digimons.guopan; Cocos2d-x + LuaJIT; cards/skill tables",
        "entities": {"path": "表/03_数码大冒险guopan/cards.csv", "id_col": "__key",
                     "names": [("name", "zh_cn")]},
        "skills": {"path": "表/03_数码大冒险guopan/skill.csv", "name_cols": ["skillName", "activeName"],
                   "desc_cols": ["describe", "simDesc"]},
    },
    {
        "short": "crusader-uc-1.3.0", "name": "数码宝贝圣十字军（九游）", "platform": "Android",
        "notes": "com.namcobandaigames.digimon_crusader.uc; Jin engine; headerless UTF-8 CSV",
        "entities": {"path": "表/04_圣十字军九游/DigimonCardMaster.csv", "no_header": True,
                     "id_idx": 0, "name_idx": 2, "skip_names": ["假资料"]},
        "skills": {"path": "表/04_圣十字军九游/SkillTable.csv", "no_header": True,
                   "name_idx": 1, "desc_idx": 2},
    },
    {
        "short": "anfeng-1.2", "name": "数码宝贝复刻", "platform": "Android",
        "notes": "com.shouyou.smbbfk.anfeng; quick-cocos2d-x Lua; Monsters_template 14k rows",
        "entities": {"path": "表/05_复刻/Monsters_template_data.csv", "id_col": "//id",
                     "names": [("name", "zh_cn")]},
        "skills": {"path": "表/05_复刻/skill_template_aligned.csv", "name_cols": ["Name"],
                   "desc_cols": ["描述"]},
    },
    {
        "short": "xiangyu-1.3000", "name": "数码宝贝相遇", "platform": "Android",
        "notes": "com.wemomo.game.smbb; Cocos2d-x Lua; 403 tables",
        "entities": {"path": "表/06_相遇/digimon_candidates_246.csv", "id_col": "xiangyu_id",
                     "names": [("name_zh", "zh_cn")]},
        "skills": {"path": "表/06_相遇/CSVSkillBase.csv", "name_cols": ["Name"], "desc_cols": ["Describe"]},
    },
    {
        "short": "soulchaser-3.1.04", "name": "Digimon Soul Chaser TW", "platform": "Android",
        "notes": "tw.com.cayenneark.dm2; Unity 2018.4.22f1 IL2CPP; 61 tables",
        "entities": {"path": "表/07_SoulChaser/soul_entities.csv", "id_col": "entity_index",
                     "names": [("name_zh_tw", "zh_tw"), ("name_zh_hk", "zh_hk"), ("name_ko", "ko")]},
    },
    {
        "short": "110-1.10.1", "name": "进化吧数码兽", "platform": "Android",
        "notes": "com.digital.game.uc; Cocos2d-x 2.x Lua; .tab decrypted",
        "entities": {"path": "表/08_进化吧/HeroAttr.tab", "id_col": "英雄ID",
                     "names": [("英雄名称", "zh_cn")], "delimiter": "\t", "skip_id_value": "#id"},
    },
    {
        "short": "ttsms-3.0.1", "name": "天天数码兽", "platform": "Android",
        "notes": "com.istorm.ttsms.uc; Unity 4.6.8f1 Mono; HeroSummary",
        "entities": {"path": "表/10_天天/ttsms_entities.csv", "id_col": "id",
                     "names": [("name", "zh_cn")]},
    },
]

# Edge-game label (in evolution_edges_all.csv) -> game short + local id->name map
EDGE_GAME_MAP = {
    "ReArise": "rearise-99.9.0",
    "源码1.12": "src112-1.12",
    "相遇": "xiangyu-1.3000",
    "SoulChaser": "soulchaser-3.1.04",
    "天天": "ttsms-3.0.1",
}
EDGE_KIND_TO_TYPE = {
    "evolve": "normal",
    "childhood": "game_specific",
    "evolve_same_name": "game_specific",
    "next_forms": "normal",
    "handbook_tree_adjacent": "game_specific",
    "grade": "normal",
    "condition": "game_specific",
    "Normal": "normal",
    "Super": "game_specific",
    "Ultimate": "game_specific",
    "": "game_specific",
}

REVIEW_CAP_PER_GAME = 200


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha16(v) -> str:
    return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _read_rows(path: Path, spec: dict):
    """Yield (id_value, names[(value, lang)], row_dict)."""
    if not path.exists():
        raise FileNotFoundError(path)
    delim = spec.get("delimiter", ",")
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        if spec.get("no_header"):
            r = csv.reader(f, delimiter=delim)
            for row in r:
                if not row:
                    continue
                try:
                    sid = row[spec["id_idx"]]
                    nm = row[spec["name_idx"]]
                except IndexError:
                    continue
                if spec.get("skip_names") and nm in spec["skip_names"]:
                    continue
                yield sid, [(nm, "zh_cn")], {}
            return
        r = csv.DictReader(f, delimiter=delim)
        for row in r:
            sid = row.get(spec["id_col"], "")
            if spec.get("skip_id_value") and sid == spec["skip_id_value"]:
                continue
            names = [(row.get(c, ""), lang) for c, lang in spec["names"]]
            yield sid, names, row


def _read_skill_rows(path: Path, spec: dict):
    """Yield (skill_id_or_None, name, description)."""
    if not path.exists():
        return
    delim = spec.get("delimiter", ",")
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        if spec.get("no_header"):
            r = csv.reader(f, delimiter=delim)
            for row in r:
                if len(row) <= max(spec.get("name_idx", 1), spec.get("desc_idx", 2)):
                    continue
                nm = row[spec["name_idx"]].strip()
                if nm:
                    yield row[spec["id_idx"]] if "id_idx" in spec else None, nm, row[spec["desc_idx"]].strip()
            return
        r = csv.DictReader(f, delimiter=delim)
        for row in r:
            nm = next((str(row.get(c, "")).strip() for c in spec.get("name_cols", []) if str(row.get(c, "")).strip()), "")
            if not nm:
                continue
            # Use the description column(s) unless the config only gave the
            # singular `desc_col` (legacy shape) — used to be silently dropped.
            desc_cols = spec.get("desc_cols") or ([spec["desc_col"]] if spec.get("desc_col") else [])
            desc = next((str(row.get(c, "")).strip() for c in desc_cols if str(row.get(c, "")).strip()), "")
            sid = row.get(spec["id_col"]) if spec.get("id_col") else None
            yield sid, nm, desc


def ingest(conn: sqlite3.Connection, library: Path, *, dry_run: bool = False,
           reports_dir: Path | None = None) -> dict:
    """Merge reverse game data into `conn`. Returns a summary dict."""
    started = _now()
    run_id = f"reverse-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}"
    reports_dir = reports_dir or REPORTS_DIR
    if not dry_run:
        reports_dir.mkdir(parents=True, exist_ok=True)
    lookup = build_lookup(conn)
    canon_norm: dict[int, set[str]] = defaultdict(set)
    for r in conn.execute(
        "SELECT id, name_zh_cn, name_zh_tw, name_en, name_ja, name_romanized FROM digimon"
    ):
        for col in ("name_zh_cn", "name_zh_tw", "name_en", "name_ja", "name_romanized"):
            k = norm_name(r[col])
            if k:
                canon_norm[r["id"]].add(k)

    summary: dict = {"run_id": run_id, "library": str(library), "started_at": started, "games": {}}
    total = defaultdict(int)

    for g in GAMES:
        short = g["short"]
        source = f"{SOURCE_PREFIX}:{short}"
        gs = {"entities": 0, "matched": 0, "ambiguous": 0, "unmatched": 0,
              "stats_rows": 0, "skills": 0, "edges_added": 0, "edges_confirmed": 0, "edges_skipped": 0,
              "aliases_added": 0, "review_queued": 0, "unmatched_names": 0}
        # ---- ensure game row -------------------------------------------------
        conn.execute(
            "INSERT OR IGNORE INTO game(name, short_name, platform, notes) VALUES(?,?,?,?)",
            [g["name"], short, g.get("platform"), g.get("notes")],
        )
        game_id = conn.execute("SELECT id FROM game WHERE short_name=?", [short]).fetchone()["id"]

        # ---- entities ---------------------------------------------------------
        ent_path = library / g["entities"]["path"]
        if not ent_path.exists():
            gs["missing_file"] = True
            summary["games"][short] = gs
            continue
        local_id_to_names: dict[str, list[tuple[str, str]]] = {}
        canonical_to_variants: dict[int, list[dict]] = defaultdict(list)
        unmatched_rows: list[dict] = []
        for sid, names, row in _read_rows(ent_path, g["entities"]):
            gs["entities"] += 1
            local_id_to_names[str(sid)] = names
            cid, status, ids = match_names(lookup, names)
            if status == "matched":
                gs["matched"] += 1
                canonical_to_variants[cid].append({"local_id": str(sid), "row": row})
                for val, lang in names:
                    val_s = str(val).strip()
                    k = norm_name(val_s)
                    if not k or k in canon_norm[cid]:
                        continue
                    cur_alias = conn.execute(
                        """INSERT OR IGNORE INTO digimon_alias
                           (digimon_id, alias, language, alias_type, source, verified)
                           VALUES(?,?,?,?,?,0)""",
                        [cid, val_s, lang, "game_translation", source],
                    )
                    if cur_alias.rowcount:
                        canon_norm[cid].add(k)
                        gs["aliases_added"] += 1
            else:
                gs[status] += 1
                if status == "ambiguous":
                    unmatched_rows.append({"local_id": str(sid), "names": [n for n, _ in names if n],
                                           "status": "ambiguous", "candidate_ids": ids})
                else:
                    unmatched_rows.append({"local_id": str(sid), "names": [n for n, _ in names if n],
                                           "status": "unmatched"})
        gs["unmatched_names"] = len(unmatched_rows)

        # ---- stats (one row per canonical digimon; variants preserved) --------
        seen_stat_ids: set[int] = set()
        for cid, variants in canonical_to_variants.items():
            extras = {"source": source, "library_table": g["entities"]["path"],
                      "variants": [v["row"] for v in variants],
                      "local_ids": [v["local_id"] for v in variants]}
            conn.execute(
                """INSERT INTO game_digimon_stats (game_id, digimon_id, extras, source)
                   VALUES(?,?,?,?)
                   ON CONFLICT(game_id, digimon_id) DO UPDATE SET
                     extras=excluded.extras, source=excluded.source""",
                [game_id, cid, json.dumps(extras, ensure_ascii=False), source],
            )
            row_id = conn.execute(
                "SELECT id FROM game_digimon_stats WHERE game_id=? AND digimon_id=?", [game_id, cid]
            ).fetchone()["id"]
            seen_stat_ids.add(row_id)
            gs["stats_rows"] += 1
            conn.execute(
                """INSERT OR IGNORE INTO provenance
                   (entity_type, entity_id, field, source, source_url, retrieved_at, confidence, value_hash, run_id)
                   VALUES('game_digimon_stats', ?, 'extras', ?, ?, ?, 'medium', ?, ?)""",
                [row_id, source, g["entities"]["path"], _now(), _sha16(extras), run_id],
            )
        # Re-running must replace the rows this source owns: drop stats rows
        # (and their provenance) that are no longer produced by the source CSVs.
        stale_stat_ids = [
            r[0] for r in conn.execute(
                "SELECT id FROM game_digimon_stats WHERE game_id=? AND source=?",
                [game_id, source],
            )
            if r[0] not in seen_stat_ids
        ]
        for stale_id in stale_stat_ids:
            conn.execute("DELETE FROM game_digimon_stats WHERE id=?", [stale_id])
            conn.execute(
                "DELETE FROM provenance WHERE entity_type='game_digimon_stats' AND entity_id=?",
                [stale_id],
            )

        # ---- skills -----------------------------------------------------------
        sk_cfg = g.get("skills")
        if sk_cfg:
            # idempotent replace of this source's game_skill rows
            conn.execute("DELETE FROM game_skill WHERE game_id=? AND source=?", [game_id, source])
            sk_path = library / sk_cfg["path"]
            # dedupe by (name) for unlinked skills; linked skills keep per-digimon rows
            links: dict[str, list[int]] = defaultdict(list)  # skill local id -> canonical ids
            if sk_cfg.get("links"):
                lp = library / sk_cfg["links"]
                if lp.exists():
                    for r in csv.DictReader(open(lp, encoding="utf-8-sig", errors="replace")):
                        lnames = local_id_to_names.get(str(r.get(sk_cfg["link_digimon"], "")))
                        if not lnames:
                            continue
                        cid, status, _ = match_names(lookup, lnames)
                        if status == "matched":
                            links[str(r.get(sk_cfg["link_skill"], ""))].append(cid)
            seen_skill_rows = set()
            for skid, name, desc in _read_skill_rows(sk_path, sk_cfg):
                targets = links.get(str(skid), []) if links else []
                if targets:
                    for cid in targets:
                        key = (name, cid)
                        if key in seen_skill_rows:
                            continue
                        seen_skill_rows.add(key)
                        conn.execute(
                            """INSERT OR IGNORE INTO game_skill
                               (game_id, digimon_id, name, description, source) VALUES(?,?,?,?,?)""",
                            [game_id, cid, name, desc or None, source],
                        )
                        gs["skills"] += 1
                else:
                    key = (name, None)
                    if key in seen_skill_rows:
                        continue
                    seen_skill_rows.add(key)
                    conn.execute(
                        """INSERT OR IGNORE INTO game_skill
                           (game_id, digimon_id, name, description, source) VALUES(?,?,?,?,?)""",
                        [game_id, None, name, desc or None, source],
                    )
                    gs["skills"] += 1

        # ---- review queue + report for unmatched/ambiguous ----------------------
        if unmatched_rows:
            outp = reports_dir / f"reverse-unmatched-{short}.csv"
            if not dry_run:
                with open(outp, "w", encoding="utf-8", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=["local_id", "names", "status", "candidate_ids"])
                    w.writeheader()
                    for u in unmatched_rows:
                        w.writerow({"local_id": u["local_id"], "names": " | ".join(u["names"]),
                                    "status": u["status"], "candidate_ids": " ".join(map(str, u.get("candidate_ids", [])))})
            for u in unmatched_rows[:REVIEW_CAP_PER_GAME]:
                detail = {"source": source, "game": short, "local_id": u["local_id"],
                          "names": u["names"], "status": u["status"],
                          "candidate_ids": u.get("candidate_ids", []),
                          "report": str(outp.name)}
                fp = hashlib.sha256((source + "|" + u["local_id"] + "|" + u["status"]).encode()).hexdigest()[:16]
                exists = conn.execute(
                    "SELECT 1 FROM manual_review_queue WHERE fingerprint=?", [fp]
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    """INSERT INTO manual_review_queue
                       (entity_type, entity_id, reason, detail, run_id, fingerprint)
                       VALUES('reverse_game_entity', NULL, ?, ?, ?, ?)""",
                    [f"{source} entity {u['local_id']} {u['status']} (name: {'/'.join(u['names'])})",
                     json.dumps(detail, ensure_ascii=False), run_id, fp],
                )
                gs["review_queued"] += 1

        summary["games"][short] = gs
        for k, v in gs.items():
            if isinstance(v, int):
                total[k] += v

    # ---- evolution edges (unified file, all games) ---------------------------
    edges_path = library / "进化链" / "evolution_edges_all.csv"
    if edges_path.exists():
        # local id -> canonical id per edge-game label
        local_maps: dict[str, dict[str, int]] = {}
        for label, short in EDGE_GAME_MAP.items():
            g = next(x for x in GAMES if x["short"] == short)
            m: dict[str, int] = {}
            ep = library / g["entities"]["path"]
            if ep.exists():
                for sid, names, _row in _read_rows(ep, g["entities"]):
                    cid, status, _ = match_names(lookup, names)
                    if status == "matched":
                        m[str(sid)] = cid
            local_maps[label] = m
        # game_id by short
        gid_by_short = {}
        for r in conn.execute("SELECT id, short_name FROM game"):
            gid_by_short[r["short_name"]] = r["id"]
        seen_owned_edges: dict[str, set[int]] = defaultdict(set)

        for row in csv.DictReader(open(edges_path, encoding="utf-8-sig")):
            label = row.get("game", "")
            short = EDGE_GAME_MAP.get(label)
            if not short:
                continue
            gs = summary["games"].setdefault(short, {})
            m = local_maps.get(label, {})
            fid = m.get(str(row.get("from_id", "")))
            tid = m.get(str(row.get("to_id", "")))
            if fid is None or tid is None or fid == tid:
                gs["edges_skipped"] = gs.get("edges_skipped", 0) + 1
                continue
            kind = row.get("edge_kind", "")
            etype = EDGE_KIND_TO_TYPE.get(kind, "game_specific")
            cond = {"edge_kind": kind, "extra1": row.get("extra1", ""), "extra2": row.get("extra2", ""),
                    "local_from_id": row.get("from_id"), "local_to_id": row.get("to_id"),
                    "source_table": row.get("source", "")}
            source = f"{SOURCE_PREFIX}:{short}"
            val_hash = _sha16(cond)
            existing = conn.execute(
                """SELECT id, source FROM evolution_edge
                   WHERE from_digimon_id=? AND to_digimon_id=? AND evolution_type=? LIMIT 1""",
                [fid, tid, etype],
            ).fetchone()
            if existing is not None:
                if existing["source"] == source:
                    seen_owned_edges[source].add(existing["id"])
                    gs["edges_skipped"] = gs.get("edges_skipped", 0) + 1
                    continue
                # same relation already present from another source: record this
                # game's corroboration as provenance instead of a duplicate edge
                conn.execute(
                    """INSERT OR IGNORE INTO provenance
                       (entity_type, entity_id, field, source, source_url, retrieved_at, confidence, value_hash, run_id)
                       VALUES('evolution_edge', ?, 'edge', ?, ?, ?, 'medium', ?, ?)""",
                    [existing["id"], source, "进化链/evolution_edges_all.csv", _now(), val_hash, run_id],
                )
                gs["edges_confirmed"] = gs.get("edges_confirmed", 0) + 1
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO evolution_edge
                   (from_digimon_id, to_digimon_id, evolution_type, condition, source, confidence, is_primary_line)
                   VALUES(?,?,?,?,?,?,0)""",
                [fid, tid, etype, json.dumps(cond, ensure_ascii=False), source, "medium"],
            )
            if cur.rowcount:
                gs["edges_added"] += 1
                eid = cur.lastrowid
                seen_owned_edges[source].add(eid)
                conn.execute(
                    """INSERT OR IGNORE INTO provenance
                       (entity_type, entity_id, field, source, source_url, retrieved_at, confidence, value_hash, run_id)
                       VALUES('evolution_edge', ?, 'edge', ?, ?, ?, 'medium', ?, ?)""",
                    [eid, source, "进化链/evolution_edges_all.csv", _now(), val_hash, run_id],
                )
            else:
                gs["edges_skipped"] = gs.get("edges_skipped", 0) + 1

        # Replace semantics for re-runs: edges owned by a reverse source but no
        # longer produced by the CSV are removed (with their provenance), and
        # corroboration provenance pointing at vanished edges is pruned.
        reverse_sources = [f"{SOURCE_PREFIX}:{short}" for short in sorted(set(EDGE_GAME_MAP.values()))]
        for source in reverse_sources:
            seen = seen_owned_edges.get(source, set())
            stale_edge_ids = [
                r[0] for r in conn.execute(
                    "SELECT id FROM evolution_edge WHERE source=?", [source]
                )
                if r[0] not in seen
            ]
            for eid in stale_edge_ids:
                conn.execute("DELETE FROM evolution_edge WHERE id=?", [eid])
        # Prune orphan provenance only AFTER every source's stale edges are gone
        # (a corroboration row from one game can point at another game's edge).
        for source in reverse_sources:
            conn.execute(
                """DELETE FROM provenance
                   WHERE source=? AND entity_type='evolution_edge'
                     AND entity_id NOT IN (SELECT id FROM evolution_edge)""",
                [source],
            )

    if any(g.get("aliases_added", 0) for g in summary["games"].values()):
        from pipeline.merge.store import CanonicalStore
        CanonicalStore(conn).rebuild_fts()

    # recompute totals after the edges stage (it mutates per-game counters)
    total = defaultdict(int)
    for gs in summary["games"].values():
        for k, v in gs.items():
            if isinstance(v, int):
                total[k] += v
    summary["totals"] = dict(total)
    summary["finished_at"] = _now()

    out = reports_dir / "reverse-ingest.json"
    if not dry_run:
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Merge reverse-engineered game data into DigiDex")
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--library", default=str(LIBRARY_DEFAULT))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--reports-dir", default=None)
    args = ap.parse_args(argv)

    db = Path(args.db)
    lib = Path(args.library)
    if not lib.is_dir():
        print(f"library not found: {lib}", file=sys.stderr)
        return 2
    if not db.exists():
        print(f"database not found: {db} (run sync_data first)", file=sys.stderr)
        return 2
    reports_dir = Path(args.reports_dir) if args.reports_dir else (db.parent / "reports")

    def _work() -> int:
        conn = connect(db)
        try:
            has = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='digimon'"
            ).fetchone()
            if not has:
                print(f"{db} has no digimon table (run sync_data first)", file=sys.stderr)
                return 2
            n = conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0]
            if not n:
                print(f"{db} has an empty digimon table (run sync_data first)", file=sys.stderr)
                return 2
            summary = ingest(conn, lib, dry_run=args.dry_run, reports_dir=reports_dir)
        finally:
            conn.close()
        if not args.dry_run:
            # The reverse ingest mutates a PUBLISHED database outside sync_data's
            # publish gate. Re-validate the mutated DB and refresh the publish
            # manifest hashes (db + report) so diagnose / self_check --gate publish
            # keep describing the actual live snapshot instead of the pre-ingest one.
            try:
                from pipeline.core.manifest import stamp_db_hash
                from pipeline.validation.validator import run_and_write

                run_and_write(db, reports_dir=reports_dir)
                stamp_db_hash(db)
            except (OSError, ValueError) as exc:
                print(f"error: reverse ingest committed but quality report/manifest refresh "
                      f"failed: {exc}", file=sys.stderr)
                return 1
        tot = summary.get("totals", {})
        print(json.dumps({"totals": tot, "dry_run": args.dry_run}, ensure_ascii=False))
        return 0

    if args.dry_run:
        return _work()
    from pipeline.core.lock import SyncLockError, db_lock_path, sync_lock

    try:
        with sync_lock(db_lock_path(db)):
            return _work()
    except SyncLockError as exc:
        print(f"error: another sync/restore holds the database lock: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
