"""SQLite database schema for the canonical Digimon database.

Design decisions (per product spec docs/product-spec.md):
- digimon.canonical_slug is the stable internal identity; external ids
  (dapi_id, wikimon_title, ...) are stored as separate columns, never PKs.
- Evolution is a directed many-to-many graph via `evolution_edge`.
- Types/fields/groups/skills are normalized into lookup + join tables.
- Per-field provenance is stored in `provenance`.
- A FTS5 virtual table backs multilingual search.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Callable
from pathlib import Path

# ---------------------------------------------------------------------------
# Schema versioning / migrations
#
# Every sync/export that opens a DB runs create_schema(), which creates the
# base tables (idempotent) and then applies MIGRATIONS for any version ahead of
# the DB's `PRAGMA user_version`. Migrations are additive and never drop or
# destroy data — an old DB is upgraded in place, so existing rows survive.
# ---------------------------------------------------------------------------
SCHEMA_VERSION = 9


class SchemaError(RuntimeError):
    """Raised when a database cannot be safely inspected, backed up or migrated."""


# Tables that make a schema-v{SCHEMA_VERSION} database publishable/restorable.
_REQUIRED_CURRENT_TABLES = frozenset({
    "digimon", "digimon_alias", "digimon_image", "digimon_relation", "digimon_skill",
    "evolution_edge", "data_conflict", "manual_review_queue", "provenance",
    "snapshot", "source_sync", "sync_run", "field_coverage", "game",
    "game_digimon_stats", "game_skill",
})
_CORE_COLUMNS = {
    "digimon": {"id", "canonical_slug", "name_en", "name_zh_cn", "name_ja", "level", "attribute"},
    "evolution_edge": {"id", "from_digimon_id", "to_digimon_id", "evolution_type", "source"},
    "snapshot": {"id", "snapshot_date", "official_count", "extended_count", "total_count"},
    "manual_review_queue": {"id", "entity_type", "reason", "status"},
}
# Tables compared row-for-row when validating a consistent backup copy.
_KEY_BACKUP_TABLES = (
    "digimon", "digimon_alias", "digimon_image", "digimon_relation", "digimon_skill",
    "evolution_edge", "data_conflict", "manual_review_queue", "provenance",
    "snapshot", "source_sync", "sync_run", "field_coverage", "game",
    "game_digimon_stats", "game_skill",
)


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """Legacy v0 -> v1: tables predate version tracking.

    Adds `digimon.level_2` for very old DBs and removes the synthetic
    placeholder snapshot row (id=1 with NULL counts) that create_schema used to
    insert — the snapshot table should only ever hold real snapshots.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(digimon)")}
    if "level_2" not in cols:
        conn.execute("ALTER TABLE digimon ADD COLUMN level_2 TEXT")
    conn.execute(
        """DELETE FROM snapshot
           WHERE id = 1 AND total_count IS NULL
             AND official_count IS NULL AND extended_count IS NULL"""
    )


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """v1 -> v2: audit-grade conflicts + dedup guarantees.

    Extends `data_conflict` to record the real source *id* of every candidate,
    the chosen value/source, all candidates as JSON, and a review status.
    Also dedups `digimon_alias` and adds unique indexes so re-running merge
    cannot insert duplicate aliases/conflicts.

    Migration must not destroy history (P1-03):
    - duplicate aliases are deduped but their source/alias_type/verified info is
      MERGED into the kept (lowest-id) row before the unique index, so no
      provenance is lost;
    - duplicate conflicts are deduped deterministically (keep the newest row)
      BEFORE creating the unique index, so a legacy DB with duplicate conflicts
      upgrades instead of raising IntegrityError.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(data_conflict)")}
    for col, ddl in (
        ("source_id_a", "ALTER TABLE data_conflict ADD COLUMN source_id_a TEXT"),
        ("source_id_b", "ALTER TABLE data_conflict ADD COLUMN source_id_b TEXT"),
        ("chosen_value", "ALTER TABLE data_conflict ADD COLUMN chosen_value TEXT"),
        ("chosen_source", "ALTER TABLE data_conflict ADD COLUMN chosen_source TEXT"),
        ("candidates", "ALTER TABLE data_conflict ADD COLUMN candidates TEXT"),
        ("review_status", "ALTER TABLE data_conflict ADD COLUMN review_status TEXT NOT NULL DEFAULT 'auto'"),
        ("resolved_at", "ALTER TABLE data_conflict ADD COLUMN resolved_at TEXT"),
    ):
        if col not in cols:
            conn.execute(ddl)
    # dedup aliases, preserving provenance: merge duplicate rows'
    # source/alias_type/verified into the kept (lowest-id) row.
    alias_rows = conn.execute(
        """SELECT id, digimon_id, alias, language, source, alias_type, verified
           FROM digimon_alias ORDER BY id"""
    ).fetchall()
    keep: dict[tuple, dict] = {}
    drop_ids: list[int] = []
    for r in alias_rows:
        key = (r["digimon_id"], r["alias"], r["language"])
        if key not in keep:
            keep[key] = dict(r)
        else:
            k = keep[key]
            sources = [s for s in (k["source"], r["source"]) if s]
            k["source"] = ",".join(dict.fromkeys(sources)) or None
            if not k["alias_type"] and r["alias_type"]:
                k["alias_type"] = r["alias_type"]
            k["verified"] = max(k["verified"] or 0, r["verified"] or 0)
            drop_ids.append(r["id"])
    for k in keep.values():
        conn.execute(
            "UPDATE digimon_alias SET source=?, alias_type=?, verified=? WHERE id=?",
            [k["source"], k["alias_type"], k["verified"], k["id"]],
        )
    if drop_ids:
        # Batch the id list: a legacy DB can hold more duplicate aliases than
        # SQLite's bound-variable limit allows in a single IN (...).
        for start in range(0, len(drop_ids), 500):
            chunk = drop_ids[start:start + 500]
            conn.execute(
                f"DELETE FROM digimon_alias WHERE id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_alias_unique "
        "ON digimon_alias(digimon_id, alias, language)"
    )
    # dedup conflicts deterministically (keep the newest row) BEFORE the unique
    # index so duplicate conflicts don't abort the migration.
    conn.execute(
        """DELETE FROM data_conflict WHERE id NOT IN (
             SELECT MAX(id) FROM data_conflict GROUP BY entity_type, entity_id, field
           )"""
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_conflict_entity_field "
        "ON data_conflict(entity_type, entity_id, field)"
    )


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """v2 -> v3: audit-grade per-source sync tracking.

    Extends `source_sync` with run metadata (run_id, started/finished),
    completeness (raw_completeness), per-stage counts (parsed/failed), the full
    normalized payload hash, and an error summary — so a run's true status for
    every source is queryable (T4).
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(source_sync)")}
    for col, ddl in (
        ("run_id", "ALTER TABLE source_sync ADD COLUMN run_id TEXT"),
        ("started_at", "ALTER TABLE source_sync ADD COLUMN started_at TEXT"),
        ("finished_at", "ALTER TABLE source_sync ADD COLUMN finished_at TEXT"),
        ("parsed_count", "ALTER TABLE source_sync ADD COLUMN parsed_count INTEGER"),
        ("failed_count", "ALTER TABLE source_sync ADD COLUMN failed_count INTEGER"),
        ("raw_completeness", "ALTER TABLE source_sync ADD COLUMN raw_completeness INTEGER"),
        ("payload_hash", "ALTER TABLE source_sync ADD COLUMN payload_hash TEXT"),
        ("error_summary", "ALTER TABLE source_sync ADD COLUMN error_summary TEXT"),
    ):
        if col not in cols:
            conn.execute(ddl)


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """v3 -> v4: field-level coverage audit (P0-2).

    Records, per digimon and audited field, whether the field is present,
    genuinely absent across all ingested sources (`no_source`), explicitly
    unclassifiable (`no_level`), a normalization miss (`unmapped`), a real
    unresolved source conflict (`conflict`), or a pipeline failure
    (`sync_failure`). verify_samples and the validator consult this to tell a
    documented data gap from a sync/pipeline bug — never treating a silent
    drop as a normal absence.
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS field_coverage (
            digimon_id INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
            field      TEXT NOT NULL,   -- zh_cn|en|ja|level|attribute|image|skills|profile
            status     TEXT NOT NULL,   -- present|no_source|no_level|unmapped|conflict|sync_failure
            sources    TEXT,            -- comma-separated sources consulted
            detail     TEXT,            -- evidence / reason
            PRIMARY KEY (digimon_id, field)
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_coverage_status ON field_coverage(status)"
    )


def _migrate_v5(conn: sqlite3.Connection) -> None:
    """v4 -> v5: image metadata (P0-3).

    Adds content_type and failure_reason to digimon_image so every cached
    image records its format and, when a download/derivation failed, why —
    the UI and quality report can then distinguish a healthy cached image
    from a broken one instead of a bare "failed".
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(digimon_image)")}
    if "content_type" not in cols:
        conn.execute("ALTER TABLE digimon_image ADD COLUMN content_type TEXT")
    if "failure_reason" not in cols:
        conn.execute("ALTER TABLE digimon_image ADD COLUMN failure_reason TEXT")


def _migrate_v6(conn: sqlite3.Connection) -> None:
    """v5 -> v6: per-run source_sync history + sync_run table (P1-1).

    source_sync is keyed by (source, run_id) so every run's per-source status
    is preserved (it was previously keyed by source alone, which overwrote
    history on each run). A `sync_run` table records run-level metadata
    (sources, status, note, snapshot date) so a specific version can be
    reconstructed and audited.
    """
    cols = conn.execute("PRAGMA table_info(source_sync)").fetchall()
    pk_cols = [r[1] for r in cols if r[5] > 0]  # PK-flagged columns
    if pk_cols == ["source"]:  # old single-source PK -> rebuild with (source, run_id)
        conn.execute("ALTER TABLE source_sync RENAME TO source_sync_old")
        conn.execute(
            """CREATE TABLE source_sync (
                source             TEXT    NOT NULL,
                run_id             TEXT    NOT NULL,
                source_updated_at  TEXT,
                last_seen_at       TEXT,
                started_at         TEXT,
                finished_at        TEXT,
                status             TEXT,   -- ok|unchanged|failed
                records            INTEGER,
                parsed_count       INTEGER,
                failed_count       INTEGER,
                raw_completeness   INTEGER,
                content_hash       TEXT,
                payload_hash       TEXT,
                error_summary      TEXT,
                PRIMARY KEY (source, run_id)
            )"""
        )
        conn.execute(
            """INSERT INTO source_sync(source, run_id, source_updated_at, last_seen_at,
               started_at, finished_at, status, records, parsed_count, failed_count,
               raw_completeness, content_hash, payload_hash, error_summary)
               SELECT source, COALESCE(run_id, 'legacy'), source_updated_at, last_seen_at, started_at,
               finished_at, status, records, parsed_count, failed_count,
               raw_completeness, content_hash, payload_hash, error_summary
               FROM source_sync_old"""
        )
        conn.execute("DROP TABLE source_sync_old")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sync_run (
            run_id        TEXT PRIMARY KEY,
            started_at    TEXT,
            finished_at   TEXT,
            status        TEXT,      -- ok|partial|failed
            sources       TEXT,      -- comma-separated source set for this run
            note          TEXT,
            snapshot_date TEXT
        )"""
    )


def _migrate_v7(conn: sqlite3.Connection) -> None:
    """v6 -> v7: provenance carries the sync run id (P1-2).

    Every provenance row now records which sync run produced it, so a field's
    origin is traceable to the specific fetch/build that wrote it, not just to
    a source name + timestamp.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(provenance)")}
    if "run_id" not in cols:
        conn.execute("ALTER TABLE provenance ADD COLUMN run_id TEXT")


def _migrate_v8(conn: sqlite3.Connection) -> None:
    """v7 -> v8: manual_review_queue becomes an auditable workflow (S1-1).

    Adds ``run_id`` (which sync run queued the item — same provenance model as
    P1-2) and ``note`` (the reviewer's resolution explanation). Combined with
    the existing ``resolved_at`` this makes the queue filterable, resolvable,
    and auditable without losing the original candidates.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(manual_review_queue)")}
    if "run_id" not in cols:
        conn.execute("ALTER TABLE manual_review_queue ADD COLUMN run_id TEXT")
    if "note" not in cols:
        conn.execute("ALTER TABLE manual_review_queue ADD COLUMN note TEXT")
    # P1 (next-stage taskbook): stable fingerprint dedups re-queued items
    # across rebuilds. Kept in v8 as an additive column so a v8 DB gains the
    # dedup contract without a destructive rebuild; NULLs are exempt from the
    # partial unique index (legacy rows keep working until re-queued with one).
    if "fingerprint" not in cols:
        conn.execute("ALTER TABLE manual_review_queue ADD COLUMN fingerprint TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_review_fingerprint "
        "ON manual_review_queue(fingerprint) WHERE fingerprint IS NOT NULL"
    )


def _migrate_v9(conn: sqlite3.Connection) -> None:
    """v8 -> v9: reverse indexes for type/field/group filters + enum CHECK scan.

    Additive only: the three M2M reverse indexes let by-type/by-field/by-group
    queries start from the lookup table instead of scanning digimon_type /
    digimon_field / digimon_group (P2 of the next-stage taskbook). The enum
    CHECK rebuild is deliberately NOT folded into this in-place migration: it
    requires scanning stored values on a real-DB copy first (unknowns stay
    legal, illegals normalize to ``unknown``) and a table-rebuild migration
    with rollback — that runs as its own reviewed step on the copy, not here.
    Backfill of review fingerprints for legacy NULL rows is likewise deferred
    to the copy pass (NULLs stay exempt from the partial unique index until
    re-queued with a fingerprint).
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dt_type ON digimon_type(type_id, digimon_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_df_field ON digimon_field(field_id, digimon_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dg_group ON digimon_group(group_id, digimon_id)"
    )


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _migrate_v1,
    2: _migrate_v2,
    3: _migrate_v3,
    4: _migrate_v4,
    5: _migrate_v5,
    6: _migrate_v6,
    7: _migrate_v7,
    8: _migrate_v8,
    9: _migrate_v9,
}


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Run pending migrations inside the caller's transaction (no commit here)."""
    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    for v in range(ver + 1, SCHEMA_VERSION + 1):
        mig = MIGRATIONS.get(v)
        if mig is not None:
            mig(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

SCHEMA_DDL: list[str] = [
    # ---- core entity -----------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS digimon (
        id                      INTEGER PRIMARY KEY,
        canonical_slug          TEXT    NOT NULL UNIQUE,
        -- names
        name_zh_cn              TEXT,
        name_zh_cn_source       TEXT,
        name_zh_cn_status       TEXT,   -- official|official_game|official_anime|community|transliteration|unverified
        name_zh_cn_verified     INTEGER NOT NULL DEFAULT 0,
        name_zh_hk              TEXT,
        name_zh_tw              TEXT,
        name_en                 TEXT,
        name_en_dub             TEXT,
        name_ja                 TEXT,
        name_romanized          TEXT,
        -- world-view attributes (canonical enums; raw preserved alongside)
        level                   TEXT,
        level_raw               TEXT,
        level_2                 TEXT,               -- secondary tag (e.g. "Xros Wars")
        attribute               TEXT,
        attribute_raw           TEXT,
        x_antibody              INTEGER NOT NULL DEFAULT 0,
        -- flags
        is_official_reference   INTEGER NOT NULL DEFAULT 0,
        is_extended             INTEGER NOT NULL DEFAULT 1,
        -- debut
        first_appearance_title  TEXT,
        first_appearance_date   TEXT,
        first_appearance_medium TEXT,
        -- images (best-known remote URLs; local cache in digimon_image)
        main_image              TEXT,
        thumbnail               TEXT,
        -- profiles
        profile_zh_cn           TEXT,
        profile_en              TEXT,
        profile_ja              TEXT,
        profile_source          TEXT,
        profile_source_url      TEXT,
        profile_verified        INTEGER NOT NULL DEFAULT 0,
        -- name origin
        name_origin             TEXT,
        -- external ids (never primary keys)
        dapi_id                 INTEGER,
        wikimon_title           TEXT,
        official_slug           TEXT,
        digimons_net_slug       TEXT,
        digidb_id               INTEGER,
        -- lifecycle / provenance
        content_hash            TEXT,
        source_last_updated     TEXT,
        created_at              TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at              TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE INDEX IF NOT EXISTS idx_digimon_level ON digimon(level);
    CREATE INDEX IF NOT EXISTS idx_digimon_attribute ON digimon(attribute);
    CREATE INDEX IF NOT EXISTS idx_digimon_official ON digimon(is_official_reference, is_extended);
    CREATE INDEX IF NOT EXISTS idx_digimon_zh ON digimon(name_zh_cn);
    CREATE INDEX IF NOT EXISTS idx_digimon_en ON digimon(name_en);
    CREATE INDEX IF NOT EXISTS idx_digimon_ja ON digimon(name_ja);
    CREATE INDEX IF NOT EXISTS idx_digimon_dapi ON digimon(dapi_id);
    CREATE INDEX IF NOT EXISTS idx_digimon_wikimon ON digimon(wikimon_title);
    """,
    # ---- aliases ---------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS digimon_alias (
        id          INTEGER PRIMARY KEY,
        digimon_id  INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        alias       TEXT    NOT NULL,
        language    TEXT,               -- zh_cn|zh_hk|zh_tw|en|ja|other
        region      TEXT,               -- cn|hk|tw|jp|na|int|other
        alias_type  TEXT    NOT NULL,   -- official|dub|romanization|old_translation|fan_translation|game_translation|anime_translation|alternative_spelling
        source      TEXT,
        verified    INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_alias_alias ON digimon_alias(alias);
    CREATE INDEX IF NOT EXISTS idx_alias_digimon ON digimon_alias(digimon_id);
    """,
    # ---- type (lookup + join) --------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS type (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,   -- canonical (English)
        name_zh     TEXT,
        name_ja     TEXT,
        notes       TEXT
    );
    CREATE TABLE IF NOT EXISTS digimon_type (
        digimon_id  INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        type_id     INTEGER NOT NULL REFERENCES type(id) ON DELETE CASCADE,
        is_primary  INTEGER NOT NULL DEFAULT 0,
        source      TEXT,
        PRIMARY KEY (digimon_id, type_id)
    );
    """,
    # ---- field (适应领域, many-to-many) ---------------------------------
    """
    CREATE TABLE IF NOT EXISTS field (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        name_zh     TEXT,
        name_ja     TEXT,
        notes       TEXT
    );
    CREATE TABLE IF NOT EXISTS digimon_field (
        digimon_id  INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        field_id    INTEGER NOT NULL REFERENCES field(id) ON DELETE CASCADE,
        source      TEXT,
        PRIMARY KEY (digimon_id, field_id)
    );
    """,
    # ---- group (组织, many-to-many) --------------------------------------
    """
    CREATE TABLE IF NOT EXISTS grp (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        name_zh     TEXT,
        description TEXT,
        source      TEXT
    );
    CREATE TABLE IF NOT EXISTS digimon_group (
        digimon_id  INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        group_id    INTEGER NOT NULL REFERENCES grp(id) ON DELETE CASCADE,
        source      TEXT,
        note        TEXT,
        PRIMARY KEY (digimon_id, group_id)
    );
    """,
    # ---- skills -----------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS skill (
        id              INTEGER PRIMARY KEY,
        match_key       TEXT,              -- normalized dedup key (name_en || name_ja)
        name_zh_cn      TEXT,
        name_en         TEXT,
        name_ja         TEXT,
        description_zh_cn TEXT,
        description_en  TEXT,
        description_ja  TEXT,
        source          TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_match ON skill(match_key);
    CREATE TABLE IF NOT EXISTS skill_alias (
        id          INTEGER PRIMARY KEY,
        skill_id    INTEGER NOT NULL REFERENCES skill(id) ON DELETE CASCADE,
        alias       TEXT    NOT NULL,
        language    TEXT,
        alias_type  TEXT,
        source      TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_skill_alias ON skill_alias(alias);
    CREATE TABLE IF NOT EXISTS digimon_skill (
        digimon_id  INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        skill_id    INTEGER NOT NULL REFERENCES skill(id) ON DELETE CASCADE,
        skill_type  TEXT    NOT NULL DEFAULT 'special_move',  -- special_move|signature_move|attack|ability|other
        is_signature INTEGER NOT NULL DEFAULT 0,
        source      TEXT,
        sort_order  INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (digimon_id, skill_id)
    );
    """,
    # ---- evolution graph (directed many-to-many) -------------------------
    """
    CREATE TABLE IF NOT EXISTS evolution_edge (
        id              INTEGER PRIMARY KEY,
        from_digimon_id INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        to_digimon_id   INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        evolution_type  TEXT    NOT NULL DEFAULT 'normal',
        condition       TEXT,
        source          TEXT,
        confidence      TEXT    NOT NULL DEFAULT 'high',  -- high|medium|low
        is_primary_line INTEGER NOT NULL DEFAULT 0,
        UNIQUE (from_digimon_id, to_digimon_id, evolution_type, source)
    );
    CREATE INDEX IF NOT EXISTS idx_edge_from ON evolution_edge(from_digimon_id);
    CREATE INDEX IF NOT EXISTS idx_edge_to ON evolution_edge(to_digimon_id);
    """,
    # ---- related forms (非进化关联) --------------------------------------
    """
    CREATE TABLE IF NOT EXISTS digimon_relation (
        id              INTEGER PRIMARY KEY,
        from_digimon_id INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        to_digimon_id   INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        relation_type   TEXT    NOT NULL,   -- variant|x_antibody|mode_change|black_variant|same_species|fusion_component|counterpart|related
        source          TEXT,
        note            TEXT,
        UNIQUE (from_digimon_id, to_digimon_id, relation_type)
    );
    """,
    # ---- images -----------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS digimon_image (
        id              INTEGER PRIMARY KEY,
        digimon_id      INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        image_type      TEXT    NOT NULL,   -- main_image|thumbnail|official_art|reference_art|sprite|card_art|anime_art|game_model
        remote_url      TEXT,
        source_page     TEXT,
        local_path      TEXT,
        width           INTEGER,
        height          INTEGER,
        transparent     INTEGER,
        sha256          TEXT,
        copyright_source TEXT,
        license_note    TEXT,
        download_status TEXT NOT NULL DEFAULT 'pending',  -- pending|downloaded|missing|failed
        fetched_at      TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_image_digimon ON digimon_image(digimon_id);
    """,
    # ---- provenance / conflicts / review ---------------------------------
    """
    CREATE TABLE IF NOT EXISTS provenance (
        id          INTEGER PRIMARY KEY,
        entity_type TEXT NOT NULL,          -- digimon|field|skill|edge|relation|image
        entity_id   INTEGER NOT NULL,
        field       TEXT NOT NULL,
        source      TEXT,
        source_url  TEXT,
        retrieved_at TEXT,
        confidence  TEXT,
        value_hash  TEXT,
        run_id      TEXT,                   -- sync run that produced this row (P1-2)
        UNIQUE (entity_type, entity_id, field, source)
    );
    CREATE INDEX IF NOT EXISTS idx_prov_entity ON provenance(entity_type, entity_id);
    """,
    """
    CREATE TABLE IF NOT EXISTS data_conflict (
        id            INTEGER PRIMARY KEY,
        entity_type   TEXT NOT NULL,
        entity_id     INTEGER,
        field         TEXT NOT NULL,
        source_a      TEXT,
        source_id_a   TEXT,              -- source-local id of value_a's record
        value_a       TEXT,
        source_b      TEXT,
        source_id_b   TEXT,              -- source-local id of value_b's record
        value_b       TEXT,
        chosen_value  TEXT,              -- canonical value selected by priority
        chosen_source TEXT,
        candidates    TEXT,              -- JSON: [{value, source, source_id}, ...]
        review_status TEXT NOT NULL DEFAULT 'auto',  -- auto|review|resolved|wontfix
        resolution    TEXT,              -- selection reason / how it was chosen
        resolved      INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL DEFAULT (datetime('now')),
        resolved_at   TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS manual_review_queue (
        id          INTEGER PRIMARY KEY,
        entity_type TEXT NOT NULL,
        entity_id   INTEGER,
        reason      TEXT NOT NULL,
        detail      TEXT,                    -- JSON payload
        status      TEXT NOT NULL DEFAULT 'open',  -- open|resolved|wontfix
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        resolved_at TEXT,
        run_id      TEXT,                    -- sync run that queued the item (S1-1)
        note        TEXT                     -- reviewer resolution explanation (S1-1)
    );
    """,
    # ---- game stats (独立于世界观) ---------------------------------------
    """
    CREATE TABLE IF NOT EXISTS game (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        short_name  TEXT,
        platform    TEXT,
        notes       TEXT
    );
    CREATE TABLE IF NOT EXISTS game_digimon_stats (
        id          INTEGER PRIMARY KEY,
        game_id     INTEGER NOT NULL REFERENCES game(id) ON DELETE CASCADE,
        digimon_id  INTEGER NOT NULL REFERENCES digimon(id) ON DELETE CASCADE,
        hp          INTEGER,
        sp          INTEGER,
        atk         INTEGER,
        def         INTEGER,
        int         INTEGER,
        spd         INTEGER,
        memory      INTEGER,
        slots       INTEGER,
        extras      TEXT,                     -- JSON for game-specific fields
        source      TEXT,
        UNIQUE (game_id, digimon_id)
    );
    -- Game-specific skills, explicitly separated from canonical world-view
    -- skills (spec §17): a game's "skill" (with game-local effect text/values)
    -- is a different concept from the canonical special-move entity.
    CREATE TABLE IF NOT EXISTS game_skill (
        id          INTEGER PRIMARY KEY,
        game_id     INTEGER NOT NULL REFERENCES game(id) ON DELETE CASCADE,
        skill_id    INTEGER REFERENCES skill(id),   -- canonical link when identifiable
        digimon_id  INTEGER REFERENCES digimon(id),
        name        TEXT NOT NULL,                  -- game-local skill name
        description TEXT,
        effect      TEXT,                           -- game-specific effect
        power       INTEGER,
        element     TEXT,
        source      TEXT,
        UNIQUE (game_id, name, digimon_id)
    );
    """,
    # ---- dataset snapshot / source sync ----------------------------------
    """
    CREATE TABLE IF NOT EXISTS snapshot (
        id                  INTEGER PRIMARY KEY,
        snapshot_date       TEXT NOT NULL,
        official_count      INTEGER,
        extended_count      INTEGER,
        total_count         INTEGER,
        source_last_updated TEXT,
        notes               TEXT
    );
    CREATE TABLE IF NOT EXISTS source_sync (
        source             TEXT NOT NULL,      -- dapi|wikimon|official|digimons_net|digidb|manual
        run_id             TEXT NOT NULL,      -- sync run this row belongs to (P1-1: history)
        source_updated_at  TEXT,
        last_seen_at       TEXT,
        started_at         TEXT,
        finished_at        TEXT,
        status             TEXT,               -- ok|unchanged|failed
        records            INTEGER,            -- fetched record count
        parsed_count       INTEGER,
        failed_count       INTEGER,
        raw_completeness   INTEGER,            -- 1 when pagination/details fully fetched
        content_hash       TEXT,               -- legacy incremental marker
        payload_hash       TEXT,               -- hash of the full normalized payload
        error_summary      TEXT,
        PRIMARY KEY (source, run_id)
    );
    CREATE TABLE IF NOT EXISTS sync_run (
        run_id        TEXT PRIMARY KEY,
        started_at    TEXT,
        finished_at   TEXT,
        status        TEXT,                    -- ok|partial|failed
        sources       TEXT,                    -- comma-separated source set for this run
        note          TEXT,
        snapshot_date TEXT
    );
    """,
    # ---- FTS5 search index ------------------------------------------------
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS digimon_fts USING fts5(
        canonical_slug,
        name_zh_cn,
        name_en,
        name_ja,
        name_romanized,
        name_en_dub,
        aliases,
        content='',
        tokenize='unicode61'
    );
    """,
    # Trigram twin (P3): substring search for >=3-char Latin/CJK queries.
    # Short queries (<3 chars) do not tokenize here and keep the LIKE path.
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS digimon_fts_trg USING fts5(
        canonical_slug,
        name_zh_cn,
        name_en,
        name_ja,
        name_romanized,
        name_en_dub,
        aliases,
        content='',
        tokenize='trigram'
    );
    """,
]


def _schema_tables(conn: sqlite3.Connection) -> list[str]:
    return sorted(
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    )


def _db_file_path(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list").fetchall():
        try:
            name, file = row[1], row[2]
        except (IndexError, KeyError):
            continue
        if name == "main" and file and str(file) != ":memory:":
            return Path(file)
    return None


def _split_sql_script(script: str) -> list[str]:
    """Split a SQL script into complete statements without executescript().

    ``Connection.executescript`` implicitly COMMITs before running, so it cannot
    participate in an atomic migration transaction. ``sqlite3.complete_statement``
    understands nested/trigger bodies and lets us execute each statement inside
    one explicit BEGIN IMMEDIATE ... COMMIT block.
    """
    statements: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = buf.strip()
            if stmt:
                statements.append(stmt)
            buf = ""
    if buf.strip():
        statements.append(buf.strip())
    return statements


def _schema_digest(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        """SELECT type, name, tbl_name, COALESCE(sql, '')
           FROM sqlite_master
           WHERE name NOT LIKE 'sqlite_%'
           ORDER BY type, name"""
    ).fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(("|".join(str(x) for x in tuple(r)) + "\n").encode("utf-8"))
    return h.hexdigest()


def _table_fingerprint(conn: sqlite3.Connection, table: str) -> dict:
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    h = hashlib.sha256()
    h.update(json.dumps(cols).encode("utf-8"))
    for row in rows:
        h.update(json.dumps([row[c] for c in cols] if isinstance(row, sqlite3.Row)
                            else list(row), default=str, ensure_ascii=False).encode("utf-8"))
        h.update(b"\n")
    return {"columns": cols, "rows": len(rows), "sha256": h.hexdigest()}


def _snapshot_facts(conn: sqlite3.Connection) -> dict:
    """Identity of a database before migration/backup: version, schema, key rows."""
    tables = _schema_tables(conn)
    key_tables = {}
    for t in _KEY_BACKUP_TABLES:
        if t in tables:
            key_tables[t] = _table_fingerprint(conn, t)
    return {
        "user_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
        "tables": tables,
        "schema_digest": _schema_digest(conn),
        "key_tables": key_tables,
        "integrity": _physical_ok(conn),
    }


def _physical_ok(conn: sqlite3.Connection) -> bool:
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        if not (len(rows) == 1 and rows[0][0] == "ok"):
            return False
        return not conn.execute("PRAGMA foreign_key_check").fetchall()
    except sqlite3.Error:
        return False


def _sidecar_state(path: Path) -> dict:
    out = {}
    for suffix in ("-wal", "-shm", "-journal"):
        p = Path(str(path) + suffix)
        out[suffix] = p.stat().st_size if p.exists() else None
    return out


def _validate_backup_copy(path: Path, facts: dict) -> None:
    """Raise SchemaError unless `path` is a complete, identical, consistent copy."""
    if not Path(path).is_file() or Path(path).stat().st_size < 16:
        raise SchemaError(f"backup copy is missing or empty: {path}")
    probe_facts = None
    try:
        conn = connect_readonly(path, immutable=True)
        try:
            if not _physical_ok(conn):
                raise SchemaError(f"backup copy failed integrity/foreign-key checks: {path}")
            probe_facts = _snapshot_facts(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise SchemaError(f"backup copy is unreadable: {path}: {exc}") from exc
    if probe_facts is None:
        raise SchemaError(f"backup copy could not be inspected: {path}")
    if probe_facts["user_version"] != facts["user_version"]:
        raise SchemaError(
            f"backup copy schema version {probe_facts['user_version']} != source "
            f"{facts['user_version']}: {path}"
        )
    if probe_facts["schema_digest"] != facts["schema_digest"]:
        raise SchemaError(f"backup copy schema structure differs from source: {path}")
    for table, fp in facts["key_tables"].items():
        got = probe_facts["key_tables"].get(table)
        if got is None:
            raise SchemaError(f"backup copy is missing table {table}: {path}")
        if got["rows"] != fp["rows"] or got["sha256"] != fp["sha256"]:
            raise SchemaError(
                f"backup copy content mismatch for {table} "
                f"(source {fp['rows']} rows, backup {got['rows']} rows): {path}"
            )


def _backup_pre_migration(conn: sqlite3.Connection, ver: int | None = None) -> Path | None:
    """Take a verified, consistent pre-migration snapshot via SQLite's backup API.

    Uses ``sqlite3.Connection.backup`` (consistent snapshot including committed
    WAL frames) into a private temp file, validates integrity, foreign keys,
    schema version/structure and key-table content against the source, then
    atomically promotes it to ``<db>.pre-migrate-v<ver>.sqlite``. Any failure,
    lock conflict or existing unverifiable backup aborts the migration; WAL/SHM
    sidecars are never deleted here.
    """
    path = _db_file_path(conn)
    if path is None:
        return None
    if conn.row_factory is not sqlite3.Row:
        conn.row_factory = sqlite3.Row
    if conn.in_transaction:
        conn.commit()
    if ver is None:
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    try:
        facts = _snapshot_facts(conn)
    except sqlite3.Error as exc:
        raise SchemaError(f"cannot inspect database before migration: {exc}") from exc
    if facts["user_version"] != ver:
        raise SchemaError(
            f"schema version changed during backup preparation ({ver} -> {facts['user_version']})"
        )
    if not facts["integrity"]:
        raise SchemaError("source database failed integrity/foreign-key check before migration")
    if "digimon" not in facts["key_tables"]:
        raise SchemaError("source database has no digimon table; refusing migration backup")
    backup = path.with_name(f"{path.name}.pre-migrate-v{ver}.sqlite")
    if backup.exists():
        try:
            _validate_backup_copy(backup, facts)
        except SchemaError as exc:
            raise SchemaError(
                f"existing pre-migration backup is not a verified copy of this database: {exc}"
            ) from exc
        return backup
    tmp = backup.with_name(f".{backup.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}")
    dest = None
    try:
        try:
            dest = sqlite3.connect(str(tmp))
            dest.execute("PRAGMA busy_timeout = 5000")
            prev_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            conn.execute("PRAGMA busy_timeout = 1500")
            try:
                conn.backup(dest, pages=-1, sleep=0.05)
                dest.commit()
            finally:
                try:
                    conn.execute(f"PRAGMA busy_timeout = {int(prev_timeout)}")
                except sqlite3.Error:
                    pass
        except sqlite3.Error as exc:
            raise SchemaError(
                f"pre-migration backup via SQLite backup API failed (locked/busy/IO): {exc}"
            ) from exc
        finally:
            if dest is not None:
                dest.close()
        _validate_backup_copy(tmp, facts)
        try:
            after = _snapshot_facts(conn)
        except sqlite3.Error as exc:
            raise SchemaError(f"cannot re-verify source database after backup: {exc}") from exc
        if (after["user_version"], after["schema_digest"], after["key_tables"]) != (
            facts["user_version"], facts["schema_digest"], facts["key_tables"]
        ):
            raise SchemaError("source database changed while the backup was being taken")
        os.replace(tmp, backup)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return backup


def _interrupted_v6_status(conn: sqlite3.Connection, ver: int, tables: list[str]) -> str:
    """Classify a legacy interrupted v6 migration (source_sync_old present).

    Returns 'none' or 'recoverable'. Any ambiguous state raises SchemaError; we
    never drop source_sync_old or pretend the migration completed.
    """
    if "source_sync_old" not in tables:
        return "none"
    if ver >= 6:
        raise SchemaError(
            "database has leftover source_sync_old at schema version "
            f"{ver}; manual inspection required (refusing to drop it)"
        )
    old_cols = {r[1] for r in conn.execute("PRAGMA table_info(source_sync_old)").fetchall()}
    if "source" not in old_cols:
        raise SchemaError("source_sync_old has no source column; refusing to guess")
    if "source_sync" in tables:
        try:
            n_new = int(conn.execute("SELECT COUNT(*) FROM source_sync").fetchone()[0])
        except sqlite3.Error as exc:
            raise SchemaError(f"cannot inspect source_sync during recovery: {exc}") from exc
        if n_new > 0:
            raise SchemaError(
                "database has rows in both source_sync and source_sync_old; "
                "interrupted v6 migration is ambiguous — manual recovery required"
            )
    return "recoverable"


def _recover_interrupted_v6(conn: sqlite3.Connection) -> None:
    """Restore source_sync from source_sync_old inside the migration transaction."""
    tables = _schema_tables(conn)
    if "source_sync_old" not in tables:
        return
    if "source_sync" in tables:
        # _interrupted_v6_status proved it has 0 rows
        conn.execute("DROP TABLE source_sync")
    conn.execute("ALTER TABLE source_sync_old RENAME TO source_sync")


def _verify_current_schema_in_txn(conn: sqlite3.Connection) -> None:
    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if ver != SCHEMA_VERSION:
        raise SchemaError(f"migration ended at schema version {ver}, expected {SCHEMA_VERSION}")
    tables = set(_schema_tables(conn))
    missing = _REQUIRED_CURRENT_TABLES - tables
    if missing:
        raise SchemaError(f"schema is incomplete after migration; missing tables: {sorted(missing)}")
    for table, required_cols in _CORE_COLUMNS.items():
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        missing_cols = required_cols - cols
        if missing_cols:
            raise SchemaError(f"table {table} is missing columns after migration: {sorted(missing_cols)}")
    if "source_sync_old" in tables:
        raise SchemaError("source_sync_old still present after migration")


def _pre_ddl_state(conn: sqlite3.Connection) -> tuple[int, list[str]]:
    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    tables = _schema_tables(conn)
    if ver > SCHEMA_VERSION:
        raise SchemaError(
            f"database schema version {ver} is newer than supported {SCHEMA_VERSION}; refusing"
        )
    if tables and "digimon" not in tables:
        raise SchemaError("existing database has an unrecognized schema (no digimon table); refusing")
    if not tables and ver != 0:
        raise SchemaError(f"schema-empty database reports version {ver}; refusing")
    return ver, tables


def create_schema(conn: sqlite3.Connection, *, backup_on_migration: bool = True) -> None:
    """Create the base schema for a fresh DB or migrate an existing one atomically.

    Safety properties (Helium P0):
    - version and existing structure are inspected BEFORE any DDL;
    - a future ``user_version`` (> SCHEMA_VERSION) is refused without touching
      the file or sidecars; schema-empty/unrecognized databases are refused;
    - pending migrations of an existing DB are preceded by a verified consistent
      backup via sqlite3.Connection.backup (failure aborts migration);
    - DDL + migrations + user_version advance run inside ONE explicit
      transaction, so any failure rolls back the original schema, rows and
      version (no orphan source_sync_old, no stray enum/version bump);
    - an interrupted legacy v6 (source_sync_old with an empty source_sync) is
      recovered only when the evidence is unambiguous, otherwise refused.
    """
    if conn.row_factory is not sqlite3.Row:
        conn.row_factory = sqlite3.Row
    try:
        ver, tables = _pre_ddl_state(conn)
    except sqlite3.Error as exc:
        raise SchemaError(f"cannot inspect database before schema setup: {exc}") from exc
    interrupted = _interrupted_v6_status(conn, ver, tables)
    existing_schema = bool(tables)
    if existing_schema and ver < SCHEMA_VERSION and backup_on_migration:
        _backup_pre_migration(conn, ver)
    if conn.in_transaction:
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise SchemaError(f"cannot start schema transaction: {exc}") from exc
    try:
        if interrupted == "recoverable":
            _recover_interrupted_v6(conn)
        for ddl in SCHEMA_DDL:
            for stmt in _split_sql_script(ddl):
                conn.execute(stmt)
        _apply_migrations(conn)
        _verify_current_schema_in_txn(conn)
        conn.commit()
    except BaseException as exc:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if isinstance(exc, SchemaError):
            raise
        if isinstance(exc, sqlite3.Error):
            raise SchemaError(f"schema setup/migration failed; rolled back: {exc}") from exc
        raise


def _db_has_data(conn: sqlite3.Connection) -> bool:
    try:
        return int(conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0]) > 0
    except sqlite3.Error:
        return False


def readonly_uri(db_path: str | Path, *, immutable: bool = False) -> str:
    """Percent-encoded SQLite read-only URI for any path.

    Hand-built ``f"file:{path}?mode=ro"`` breaks on '#' (fragment), '?' (query),
    '%' (escape) and spaces; ``Path.as_uri()`` percent-encodes the path properly
    (``file:///D:/dir%20x/a%23b.sqlite``). ``immutable=True`` opens without
    creating/updating -wal/-shm sidecars (only sound when no uncheckpointed WAL
    exists).
    """
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return uri + "&immutable=1" if immutable else uri


def write_uri(db_path: str | Path) -> str:
    """Percent-encoded SQLite read-write URI that NEVER creates a missing file."""
    return Path(db_path).resolve().as_uri() + "?mode=rw"


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection with sane pragmas for read/write."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def connect_readonly(db_path: str | Path, *, immutable: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection in read-only mode (for the API)."""
    conn = sqlite3.connect(readonly_uri(db_path, immutable=immutable), uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def checkpoint_and_close(conn: sqlite3.Connection) -> bool:
    """Fold any WAL content into the main DB file and close the connection.

    Used before an atomic replace so the .sqlite file alone is complete and
    self-contained (the WAL/SHM sidecar files become removable). Returns True
    when the main file is self-contained; False when the checkpoint failed
    (caller must NOT publish, or the replaced file could silently lack WAL
    content — P1-1).

    The PRAGMA's return row is ``(busy, log_frames, checkpointed_frames)``:
    ``busy != 0`` means another connection still held the WAL, so the checkpoint
    returned with frames unflushed — treat that as failure, not success (P2-08).
    """
    try:
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        return False
    busy = int(row[0]) if row else -1
    if busy != 0:
        # WAL was busy (another connection) — the main file may be missing
        # unflushed frames. Close and report failure so we never publish it.
        try:
            conn.close()
        except sqlite3.Error:
            pass
        return False
    conn.close()
    return True


def cleanup_db_files(path: str | Path) -> None:
    """Remove a SQLite database and its WAL/SHM sidecars if they exist.

    Used to dispose of candidate databases and to guarantee no temp files leak.
    """
    p = Path(path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        sidecar = Path(f"{p}{suffix}")
        try:
            if sidecar.exists():
                sidecar.unlink()
        except OSError:
            pass


def cleanup_sidecars(path: str | Path) -> None:
    """Remove only the WAL/SHM/journal sidecars of a SQLite file.

    Leaves the main `.sqlite` file in place (e.g. a kept partial candidate),
    ensuring no sidecar temp files leak.
    """
    p = Path(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{p}{suffix}")
        try:
            if sidecar.exists():
                sidecar.unlink()
        except OSError:
            pass


_SQLITE_HEADER = b"SQLite format 3\x00"


def _has_unhandled_sidecars(path: Path) -> bool:
    """True when WAL/journal sidecars make a consistent read unprovable."""
    journal = Path(str(path) + "-journal")
    wal = Path(str(path) + "-wal")
    return journal.exists() or (wal.exists() and wal.stat().st_size > 0)


def verify_integrity(db_path: str | Path) -> bool:
    """Physical SQLite integrity only (non-empty, real SQLite file, integrity_check).

    A zero-byte file is NOT a valid database (SQLite itself treats it as an
    empty DB and ``integrity_check`` returns ok) — reject it here. Unhandled
    WAL/journal sidecars mean the main file alone is not provably consistent.
    """
    p = Path(db_path)
    try:
        if not p.is_file() or p.stat().st_size < 16:
            return False
        with p.open("rb") as fh:
            if fh.read(16) != _SQLITE_HEADER:
                return False
        if _has_unhandled_sidecars(p):
            return False
        conn = connect_readonly(p, immutable=True)
    except (OSError, sqlite3.Error):
        return False
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        return len(rows) == 1 and rows[0][0] == "ok"
    except sqlite3.Error:
        return False
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def verify_schema_compatible(db_path: str | Path) -> bool:
    """True when the DB is either a fresh/empty DB or a migratable DigiDex schema."""
    p = Path(db_path)
    if not p.is_file() or not verify_integrity(p):
        return False
    try:
        conn = connect_readonly(p, immutable=True)
        try:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = _schema_tables(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if ver > SCHEMA_VERSION:
        return False
    if not tables:
        return ver == 0
    return "digimon" in tables and ver >= 0


def verify_publishable_database(db_path: str | Path, *, require_business_rows: bool = True) -> bool:
    """Gate before a database may be published/restored as the live dataset.

    Combines physical integrity, current schema version/structure, empty
    ``foreign_key_check`` and (by default) non-empty business data (digimon +
    snapshot rows). A legal schema-valid empty business DB is not deleted; use
    ``require_business_rows=False`` for backup validation of such a DB.
    """
    p = Path(db_path)
    if not verify_integrity(p):
        return False
    if any(Path(str(p) + s).exists() for s in ("-wal", "-shm", "-journal")):
        return False
    try:
        conn = connect_readonly(p, immutable=True)
    except sqlite3.Error:
        return False
    try:
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if ver != SCHEMA_VERSION:
            return False
        tables = set(_schema_tables(conn))
        if not _REQUIRED_CURRENT_TABLES <= tables:
            return False
        for table, required_cols in _CORE_COLUMNS.items():
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not required_cols <= cols:
                return False
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            return False
        if require_business_rows:
            if int(conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0]) < 1:
                return False
            if conn.execute("SELECT COUNT(*) FROM snapshot").fetchone()[0] < 1:
                return False
        return True
    except sqlite3.Error:
        return False
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
