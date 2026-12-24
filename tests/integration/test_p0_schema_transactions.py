"""P0 transaction/integrity remediation tests (synthetic temp SQLite only).

Covers the four supervisor reproductions:
1. zero-byte file must NOT pass verify_integrity / publishable gates;
2. future user_version is refused without changing main file/sidecars;
3. committed WAL data is included by the backup-API pre-migration snapshot
   (and copy2-style empty backups are rejected as existing backups);
4. failed migrations roll back atomically (no orphan source_sync_old, no
   version bump), interrupted legacy v6 is recovered only with clear evidence.
Also exercises real historical old schemas (v0..v8), not current schema+pragma.
"""
from __future__ import annotations

import hashlib
import sqlite3

import pytest

from pipeline.core import schema
from pipeline.core.backup import BackupError, validate_backup


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# 1. zero-byte / empty / corrupt files
# ---------------------------------------------------------------------------
def test_zero_byte_database_is_not_integrity_or_publishable(tmp_path):
    zero = tmp_path / "zero.sqlite"
    zero.write_bytes(b"")
    assert schema.verify_integrity(zero) is False
    assert schema.verify_schema_compatible(zero) is False
    assert schema.verify_publishable_database(zero, require_business_rows=False) is False
    assert schema.verify_publishable_database(zero) is False

    # validate_backup must reject a backup whose database copy is zero bytes
    bdir = tmp_path / "backup"
    bdir.mkdir()
    (bdir / "digidex.sqlite").write_bytes(b"")
    (bdir / "backup.json").write_text(f'{{"files": {{}}, "database_sha256": "{_sha(zero)}"}}', "utf-8")
    with pytest.raises(BackupError):
        validate_backup(bdir)


def test_schema_empty_database_refused_but_valid_empty_business_db_kept(tmp_path):
    # a file with sqlite header but no schema, version 0 -> fresh DB is allowed
    fresh = tmp_path / "fresh.sqlite"
    conn = sqlite3.connect(fresh)
    schema.create_schema(conn)
    conn.close()
    # schema-valid but 0 business rows: legal empty business DB is NOT deleted
    # and backup validation accepts it; publishable business gate rejects it.
    assert fresh.exists()
    assert schema.verify_integrity(fresh) is True
    assert schema.verify_publishable_database(fresh, require_business_rows=False) is True
    assert schema.verify_publishable_database(fresh, require_business_rows=True) is False

    # schema-empty with a non-zero version -> refused, file untouched
    weird = tmp_path / "weird.sqlite"
    c = sqlite3.connect(weird)
    c.execute("CREATE TABLE unrelated(x)")
    c.execute("PRAGMA user_version = 3")
    c.commit()
    c.close()
    before = _sha(weird)
    c = sqlite3.connect(weird)
    with pytest.raises(schema.SchemaError, match="unrecognized|no digimon"):
        schema.create_schema(c)
    c.close()
    assert _sha(weird) == before


# ---------------------------------------------------------------------------
# 2. future user_version refused before any DDL, main/sidecars unchanged
# ---------------------------------------------------------------------------
def test_future_user_version_refused_without_touching_files(tmp_path):
    db = tmp_path / "future.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE digimon(id INTEGER PRIMARY KEY, canonical_slug TEXT)")
    conn.execute("INSERT INTO digimon VALUES(1, 'agumon')")
    conn.execute("PRAGMA user_version = 999")
    conn.commit()
    conn.close()
    # open a connection first: SQLite itself may create -wal/-shm once; snapshot
    # after that so we prove create_schema() touches neither main nor sidecars.
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version").fetchone()
    before = {p.name: _sha(p) for p in tmp_path.iterdir() if p.name.startswith("future.sqlite")}
    try:
        with pytest.raises(schema.SchemaError, match="newer than supported"):
            schema.create_schema(conn, backup_on_migration=False)
    finally:
        conn.close()
    after = {p.name: _sha(p) for p in tmp_path.iterdir() if p.name.startswith("future.sqlite")}
    assert after == before
    assert not list(tmp_path.glob("future.sqlite.pre-migrate-*"))
    assert schema.verify_schema_compatible(db) is False


# ---------------------------------------------------------------------------
# 3. WAL-safe pre-migration backup (backup API, verification, no blind reuse)
# ---------------------------------------------------------------------------
def _make_v8_db(path):
    """Minimal but structurally real v8-like DB with all P0-3 key tables."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE digimon (
            id INTEGER PRIMARY KEY, canonical_slug TEXT NOT NULL UNIQUE,
            name_zh_cn TEXT, name_zh_cn_source TEXT, name_zh_cn_status TEXT,
            name_zh_cn_verified INTEGER DEFAULT 0, name_zh_hk TEXT, name_zh_tw TEXT,
            name_en TEXT, name_en_dub TEXT, name_ja TEXT, name_romanized TEXT,
            level TEXT, level_raw TEXT, level_2 TEXT, attribute TEXT, attribute_raw TEXT,
            x_antibody INTEGER DEFAULT 0, is_official_reference INTEGER DEFAULT 0,
            is_extended INTEGER DEFAULT 1, first_appearance_title TEXT,
            first_appearance_date TEXT, first_appearance_medium TEXT,
            main_image TEXT, thumbnail TEXT, profile_zh_cn TEXT, profile_en TEXT,
            profile_ja TEXT, profile_source TEXT, profile_source_url TEXT,
            profile_verified INTEGER DEFAULT 0, name_origin TEXT, dapi_id INTEGER,
            wikimon_title TEXT, official_slug TEXT, digimons_net_slug TEXT,
            digidb_id INTEGER, content_hash TEXT, source_last_updated TEXT,
            created_at TEXT, updated_at TEXT
        );
        CREATE TABLE digimon_alias (
            id INTEGER PRIMARY KEY, digimon_id INTEGER, alias TEXT, language TEXT,
            region TEXT, alias_type TEXT, source TEXT, verified INTEGER DEFAULT 0
        );
        CREATE TABLE snapshot (
            id INTEGER PRIMARY KEY, snapshot_date TEXT, official_count INTEGER,
            extended_count INTEGER, total_count INTEGER, source_last_updated TEXT, notes TEXT
        );
        CREATE TABLE data_conflict (
            id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER,
            field TEXT NOT NULL, source_a TEXT, source_id_a TEXT, value_a TEXT,
            source_b TEXT, source_id_b TEXT, value_b TEXT, chosen_value TEXT,
            chosen_source TEXT, candidates TEXT, resolution TEXT,
            review_status TEXT NOT NULL DEFAULT 'auto', resolved INTEGER DEFAULT 0,
            resolved_at TEXT, created_at TEXT
        );
        CREATE TABLE source_sync (
            source TEXT NOT NULL, run_id TEXT NOT NULL, source_updated_at TEXT,
            last_seen_at TEXT, started_at TEXT, finished_at TEXT, status TEXT,
            records INTEGER, parsed_count INTEGER, failed_count INTEGER,
            raw_completeness INTEGER, content_hash TEXT, payload_hash TEXT,
            error_summary TEXT, PRIMARY KEY (source, run_id)
        );
        CREATE TABLE sync_run (
            run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT,
            sources TEXT, note TEXT, snapshot_date TEXT
        );
        CREATE TABLE provenance (
            id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER NOT NULL,
            field TEXT NOT NULL, source TEXT, source_url TEXT, retrieved_at TEXT,
            confidence TEXT, value_hash TEXT, run_id TEXT,
            UNIQUE (entity_type, entity_id, field, source)
        );
        CREATE TABLE manual_review_queue (
            id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER,
            reason TEXT NOT NULL, detail TEXT, status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT DEFAULT (datetime('now')), resolved_at TEXT,
            run_id TEXT, note TEXT, fingerprint TEXT
        );
        CREATE UNIQUE INDEX idx_review_fingerprint
            ON manual_review_queue(fingerprint) WHERE fingerprint IS NOT NULL;
        CREATE TABLE digimon_image (
            id INTEGER PRIMARY KEY, digimon_id INTEGER NOT NULL, image_type TEXT NOT NULL,
            remote_url TEXT, source_page TEXT, local_path TEXT, width INTEGER,
            height INTEGER, transparent INTEGER, sha256 TEXT, copyright_source TEXT,
            license_note TEXT, download_status TEXT NOT NULL DEFAULT 'pending',
            fetched_at TEXT, content_type TEXT, failure_reason TEXT
        );
        CREATE TABLE digimon_relation (
            id INTEGER PRIMARY KEY, from_digimon_id INTEGER, to_digimon_id INTEGER,
            relation_type TEXT, source TEXT, note TEXT
        );
        CREATE TABLE field_coverage (
            digimon_id INTEGER NOT NULL, field TEXT NOT NULL, status TEXT NOT NULL,
            sources TEXT, detail TEXT, PRIMARY KEY (digimon_id, field)
        );
        """
    )
    conn.execute("INSERT INTO digimon(id, canonical_slug, name_en, name_zh_cn, level, attribute) "
                 "VALUES(1,'agumon','Agumon','亚古兽','child','vaccine')")
    conn.execute("INSERT INTO digimon_alias(digimon_id, alias, language, alias_type) VALUES(1,'Agu','en','official')")
    conn.execute("INSERT INTO snapshot(snapshot_date, official_count, extended_count, total_count) VALUES('2026-01-01',1,0,1)")
    conn.execute("INSERT INTO data_conflict(entity_type, entity_id, field, source_a, value_a, source_b, value_b) "
                 "VALUES('digimon',1,'level','dapi','child','official','adult')")
    conn.execute("INSERT INTO source_sync(source, run_id, status, records) VALUES('dapi','run-1','ok',1)")
    conn.execute("INSERT INTO sync_run(run_id, status, sources, snapshot_date) VALUES('run-1','ok','dapi','2026-01-01')")
    conn.execute("INSERT INTO provenance(entity_type, entity_id, field, source, value_hash, run_id) "
                 "VALUES('digimon',1,'level','dapi','h1','run-1')")
    conn.execute("INSERT INTO manual_review_queue(entity_type, reason, status) VALUES('digimon','needs review','open')")
    conn.execute("INSERT INTO digimon_image(digimon_id, image_type, remote_url, download_status) "
                 "VALUES(1,'main_image','https://digi-api.com/a.png','pending')")
    conn.execute("PRAGMA user_version = 8")
    conn.commit()
    return conn


def _downgrade_to_v5(conn):
    """Turn the v8-like fixture into a real v5-shape (legacy source_sync PK)."""
    conn.executescript(
        """
        DROP TABLE source_sync;
        CREATE TABLE source_sync (
            source TEXT NOT NULL PRIMARY KEY, run_id TEXT, source_updated_at TEXT,
            last_seen_at TEXT, started_at TEXT, finished_at TEXT, status TEXT,
            records INTEGER, parsed_count INTEGER, failed_count INTEGER,
            raw_completeness INTEGER, content_hash TEXT, payload_hash TEXT,
            error_summary TEXT
        );
        DROP TABLE sync_run;
        DROP TABLE provenance;
        CREATE TABLE provenance (
            id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER NOT NULL,
            field TEXT NOT NULL, source TEXT, source_url TEXT, retrieved_at TEXT,
            confidence TEXT, value_hash TEXT,
            UNIQUE (entity_type, entity_id, field, source)
        );
        DROP TABLE manual_review_queue;
        CREATE TABLE manual_review_queue (
            id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER,
            reason TEXT NOT NULL, detail TEXT, status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT DEFAULT (datetime('now')), resolved_at TEXT
        );
        DROP TABLE digimon_image;
        CREATE TABLE digimon_image (
            id INTEGER PRIMARY KEY, digimon_id INTEGER NOT NULL, image_type TEXT NOT NULL,
            remote_url TEXT, source_page TEXT, local_path TEXT, width INTEGER,
            height INTEGER, transparent INTEGER, sha256 TEXT, copyright_source TEXT,
            license_note TEXT, download_status TEXT NOT NULL DEFAULT 'pending',
            fetched_at TEXT
        );
        """
    )
    conn.execute("INSERT INTO source_sync(source, run_id, status, records, content_hash) "
                 "VALUES('dapi','run-1','ok',1,'h-old')")
    conn.execute("INSERT INTO provenance(entity_type, entity_id, field, source, value_hash) "
                 "VALUES('digimon',1,'level','dapi','h1')")
    conn.execute("INSERT INTO manual_review_queue(entity_type, reason, status) VALUES('digimon','needs review','open')")
    conn.execute("INSERT INTO digimon_image(digimon_id, image_type, remote_url, download_status) "
                 "VALUES(1,'main_image','https://digi-api.com/a.png','pending')")
    conn.execute("PRAGMA user_version = 5")
    conn.commit()


def test_premigration_backup_uses_backup_api_and_includes_committed_wal(tmp_path):
    db = tmp_path / "walcopy.sqlite"
    conn = schema.connect(db)
    schema.create_schema(conn)
    conn.close()
    # keep a WAL-mode writer open with a committed but uncheckpointed row
    w = schema.connect(db)
    w.execute("INSERT INTO digimon(id, canonical_slug, name_en) VALUES(2,'greymon','Greymon')")
    w.commit()
    wal = tmp_path / "walcopy.sqlite-wal"
    assert wal.exists() and wal.stat().st_size > 0
    # force a migration-like pre-backup snapshot while WAL is uncheckpointed
    w.execute("PRAGMA user_version = 8")
    w.commit()
    backup = schema._backup_pre_migration(w, 8)
    assert backup is not None and backup.exists()
    # the backup contains the committed WAL row (old copy2 backup had 0 rows)
    assert w.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 1
    chk = sqlite3.connect(backup)
    try:
        assert chk.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 1
        assert chk.execute("SELECT name_en FROM digimon").fetchone()[0] == "Greymon"
        assert chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        chk.close()
    w.close()


def test_existing_unverifiable_or_empty_premigration_backup_refuses_migration(tmp_path):
    db = tmp_path / "badv8.sqlite"
    _make_v8_db(db).close()
    conn = sqlite3.connect(db)
    # downgrade to v5 using the helper DB (helper takes conn)
    _downgrade_to_v5(conn)
    conn.close()
    # an old "identity-less"/empty backup exists under the target name
    bad_backup = tmp_path / "badv8.sqlite.pre-migrate-v5.sqlite"
    b = sqlite3.connect(bad_backup)
    b.execute("PRAGMA user_version = 5")
    b.close()
    before = _sha(db)
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(schema.SchemaError, match="pre-migration backup"):
            schema.create_schema(conn)
    finally:
        conn.close()
    assert _sha(db) == before
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 5
    assert {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")} >= {"source_sync", "digimon"}
    c.close()


def test_premigration_backup_locked_aborts_migration(tmp_path):
    db = tmp_path / "busy.sqlite"
    _make_v8_db(db).close()
    conn = sqlite3.connect(db)
    _downgrade_to_v5(conn)
    conn.close()
    before = _sha(db)
    blocker = sqlite3.connect(db)
    blocker.execute("BEGIN EXCLUSIVE")
    blocker.execute("SELECT COUNT(*) FROM digimon").fetchone()
    conn = sqlite3.connect(db, timeout=0.2)
    try:
        with pytest.raises(schema.SchemaError, match="locked|backup"):
            schema.create_schema(conn)
    finally:
        conn.close()
        blocker.rollback()
        blocker.close()
    assert _sha(db) == before
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 5
    c.close()


# ---------------------------------------------------------------------------
# 4. atomic migrations / real historical schemas / interrupted v6
# ---------------------------------------------------------------------------
class _FailingConn(sqlite3.Connection):
    """sqlite3.Connection that can fail on a matching SQL statement or commit."""

    fail_pattern: str | None = None
    fail_commit = False

    def execute(self, sql, *args, **kwargs):
        if self.fail_pattern and self.fail_pattern.lower() in str(sql).lower():
            raise sqlite3.OperationalError(f"injected failure on: {self.fail_pattern}")
        return super().execute(sql, *args, **kwargs)

    def commit(self):
        if self.fail_commit:
            self.fail_commit = False
            raise sqlite3.OperationalError("injected commit failure")
        return super().commit()


def _open_failing(path, **attrs):
    conn = sqlite3.connect(path, factory=_FailingConn)
    conn.row_factory = sqlite3.Row
    for k, v in attrs.items():
        setattr(conn, k, v)
    return conn


@pytest.mark.parametrize("pattern", [
    "ALTER TABLE source_sync RENAME",
    "CREATE TABLE source_sync (",
    "INSERT INTO source_sync(",
    "DROP TABLE source_sync_old",
])
def test_v6_migration_fault_injection_rolls_back(tmp_path, pattern):
    db = tmp_path / "fault.sqlite"
    _make_v8_db(db).close()
    plain = sqlite3.connect(db)
    _downgrade_to_v5(plain)
    plain.close()
    conn = _open_failing(db, fail_pattern=pattern)
    try:
        with pytest.raises(schema.SchemaError, match="rolled back"):
            schema.create_schema(conn)
    finally:
        conn.close()
    c = sqlite3.connect(db)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 5
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "source_sync" in names and "source_sync_old" not in names
        pk = [r[1] for r in c.execute("PRAGMA table_info(source_sync)") if r[5] > 0]
        assert pk == ["source"]
        assert c.execute("SELECT run_id FROM source_sync WHERE source='dapi'").fetchone()[0] == "run-1"
        # v6 create of sync_run and v7/v8 column additions were rolled back too
        assert "sync_run" not in names
        assert "run_id" not in {r[1] for r in c.execute("PRAGMA table_info(provenance)")}
        assert "note" not in {r[1] for r in c.execute("PRAGMA table_info(manual_review_queue)")}
        assert c.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 1
    finally:
        c.close()


def test_v6_migration_commit_fault_rolls_back(tmp_path):
    db = tmp_path / "commitfault.sqlite"
    _make_v8_db(db).close()
    plain = sqlite3.connect(db)
    _downgrade_to_v5(plain)
    plain.close()
    conn = _open_failing(db, fail_commit=True)
    try:
        with pytest.raises(schema.SchemaError, match="rolled back"):
            schema.create_schema(conn)
    finally:
        conn.close()
    c = sqlite3.connect(db)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 5
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "source_sync_old" not in names and "sync_run" not in names
        assert c.execute("SELECT run_id FROM source_sync WHERE source='dapi'").fetchone()[0] == "run-1"
    finally:
        c.close()


def test_interrupted_v6_recovered_only_with_unambiguous_evidence(tmp_path):
    # evidence: legacy source_sync_old has the row, new source_sync is empty
    db = tmp_path / "recover.sqlite"
    _make_v8_db(db).close()
    plain = sqlite3.connect(db)
    _downgrade_to_v5(plain)
    plain.execute("ALTER TABLE source_sync RENAME TO source_sync_old")
    plain.execute(
        """CREATE TABLE source_sync (
            source TEXT NOT NULL, run_id TEXT NOT NULL, source_updated_at TEXT,
            last_seen_at TEXT, started_at TEXT, finished_at TEXT, status TEXT,
            records INTEGER, parsed_count INTEGER, failed_count INTEGER,
            raw_completeness INTEGER, content_hash TEXT, payload_hash TEXT,
            error_summary TEXT, PRIMARY KEY (source, run_id))"""
    )
    plain.commit()
    plain.close()
    conn = sqlite3.connect(db)
    schema.create_schema(conn)
    conn.close()
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "source_sync_old" not in names
    row = c.execute("SELECT source, run_id, records FROM source_sync").fetchone()
    assert tuple(row) == ("dapi", "run-1", 1)
    c.close()

    # ambiguous: both source_sync_old and non-empty source_sync -> refuse
    amb = tmp_path / "ambiguous.sqlite"
    _make_v8_db(amb).close()
    p = sqlite3.connect(amb)
    _downgrade_to_v5(p)
    p.execute("ALTER TABLE source_sync RENAME TO source_sync_old")
    p.execute(
        """CREATE TABLE source_sync (
            source TEXT NOT NULL, run_id TEXT NOT NULL, status TEXT,
            PRIMARY KEY (source, run_id))"""
    )
    p.execute("INSERT INTO source_sync(source, run_id, status) VALUES('wikimon','run-2','ok')")
    p.commit()
    p.close()
    before = _sha(amb)
    conn = sqlite3.connect(amb)
    try:
        with pytest.raises(schema.SchemaError, match="ambiguous"):
            schema.create_schema(conn)
    finally:
        conn.close()
    assert _sha(amb) == before
    c = sqlite3.connect(amb)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "source_sync_old" in names
    assert c.execute("SELECT COUNT(*) FROM source_sync").fetchone()[0] == 1
    c.close()

    # orphan at current version -> refuse (never silently drop)
    orphan = tmp_path / "orphan.sqlite"
    _make_v8_db(orphan).close()
    o = sqlite3.connect(orphan)
    o.execute("CREATE TABLE source_sync_old(source TEXT)")
    o.execute("INSERT INTO source_sync_old VALUES('x')")
    o.commit()
    o.close()
    conn = sqlite3.connect(orphan)
    try:
        with pytest.raises(schema.SchemaError, match="manual inspection"):
            schema.create_schema(conn)
    finally:
        conn.close()


def _legacy_old_schema_db(path, ver: int):
    """Create a realistic historical schema at version `ver` (0..8)."""
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE digimon (
            id INTEGER PRIMARY KEY, canonical_slug TEXT NOT NULL UNIQUE,
            name_zh_cn TEXT, name_zh_cn_source TEXT, name_zh_cn_status TEXT,
            name_zh_cn_verified INTEGER DEFAULT 0, name_zh_hk TEXT, name_zh_tw TEXT,
            name_en TEXT, name_en_dub TEXT, name_ja TEXT, name_romanized TEXT,
            level TEXT, level_raw TEXT, level_2 TEXT, attribute TEXT, attribute_raw TEXT,
            x_antibody INTEGER DEFAULT 0, is_official_reference INTEGER DEFAULT 0,
            is_extended INTEGER DEFAULT 1, first_appearance_title TEXT,
            first_appearance_date TEXT, first_appearance_medium TEXT,
            main_image TEXT, thumbnail TEXT, profile_zh_cn TEXT, profile_en TEXT,
            profile_ja TEXT, profile_source TEXT, profile_source_url TEXT,
            profile_verified INTEGER DEFAULT 0, name_origin TEXT, dapi_id INTEGER,
            wikimon_title TEXT, official_slug TEXT, digimons_net_slug TEXT,
            digidb_id INTEGER, content_hash TEXT, source_last_updated TEXT,
            created_at TEXT, updated_at TEXT
        );
        CREATE TABLE digimon_alias (
            id INTEGER PRIMARY KEY, digimon_id INTEGER, alias TEXT, language TEXT,
            region TEXT, alias_type TEXT, source TEXT, verified INTEGER DEFAULT 0
        );
        CREATE TABLE snapshot (
            id INTEGER PRIMARY KEY, snapshot_date TEXT, official_count INTEGER,
            extended_count INTEGER, total_count INTEGER, source_last_updated TEXT, notes TEXT
        );
        """
    )
    dc_cols = (
        "id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER, field TEXT NOT NULL, "
        "source_a TEXT, value_a TEXT, source_b TEXT, value_b TEXT, resolution TEXT, resolved INTEGER DEFAULT 0, created_at TEXT"
        if ver < 2 else
        "id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER, field TEXT NOT NULL, "
        "source_a TEXT, source_id_a TEXT, value_a TEXT, source_b TEXT, source_id_b TEXT, value_b TEXT, "
        "chosen_value TEXT, chosen_source TEXT, candidates TEXT, resolution TEXT, "
        "review_status TEXT NOT NULL DEFAULT 'auto', resolved INTEGER DEFAULT 0, resolved_at TEXT, created_at TEXT"
    )
    c.execute(f"CREATE TABLE data_conflict ({dc_cols})")
    if ver >= 3:
        if ver < 6:
            c.execute(
                """CREATE TABLE source_sync (
                    source TEXT NOT NULL PRIMARY KEY, run_id TEXT, source_updated_at TEXT,
                    last_seen_at TEXT, started_at TEXT, finished_at TEXT, status TEXT,
                    records INTEGER, parsed_count INTEGER, failed_count INTEGER,
                    raw_completeness INTEGER, content_hash TEXT, payload_hash TEXT, error_summary TEXT)"""
            )
        else:
            c.execute(
                """CREATE TABLE source_sync (
                    source TEXT NOT NULL, run_id TEXT NOT NULL, source_updated_at TEXT,
                    last_seen_at TEXT, started_at TEXT, finished_at TEXT, status TEXT,
                    records INTEGER, parsed_count INTEGER, failed_count INTEGER,
                    raw_completeness INTEGER, content_hash TEXT, payload_hash TEXT,
                    error_summary TEXT, PRIMARY KEY (source, run_id))"""
            )
    if ver >= 4:
        c.execute(
            """CREATE TABLE field_coverage (
                digimon_id INTEGER NOT NULL, field TEXT NOT NULL, status TEXT NOT NULL,
                sources TEXT, detail TEXT, PRIMARY KEY (digimon_id, field))"""
        )
    if ver >= 5:
        c.execute(
            """CREATE TABLE digimon_image (
                id INTEGER PRIMARY KEY, digimon_id INTEGER NOT NULL, image_type TEXT NOT NULL,
                remote_url TEXT, source_page TEXT, local_path TEXT, width INTEGER, height INTEGER,
                transparent INTEGER, sha256 TEXT, copyright_source TEXT, license_note TEXT,
                download_status TEXT NOT NULL DEFAULT 'pending', fetched_at TEXT,
                content_type TEXT, failure_reason TEXT)"""
        )
    if ver >= 6:
        c.execute(
            """CREATE TABLE sync_run (
                run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT,
                sources TEXT, note TEXT, snapshot_date TEXT)"""
        )
    if ver >= 7:
        c.execute(
            """CREATE TABLE provenance (
                id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER NOT NULL,
                field TEXT NOT NULL, source TEXT, source_url TEXT, retrieved_at TEXT,
                confidence TEXT, value_hash TEXT, run_id TEXT,
                UNIQUE (entity_type, entity_id, field, source))"""
        )
    else:
        c.execute(
            """CREATE TABLE provenance (
                id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER NOT NULL,
                field TEXT NOT NULL, source TEXT, source_url TEXT, retrieved_at TEXT,
                confidence TEXT, value_hash TEXT,
                UNIQUE (entity_type, entity_id, field, source))"""
        )
    if ver >= 8:
        c.execute(
            """CREATE TABLE manual_review_queue (
                id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER,
                reason TEXT NOT NULL, detail TEXT, status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT DEFAULT (datetime('now')), resolved_at TEXT,
                run_id TEXT, note TEXT, fingerprint TEXT)"""
        )
        c.execute("CREATE UNIQUE INDEX idx_review_fingerprint ON manual_review_queue(fingerprint) WHERE fingerprint IS NOT NULL")
    else:
        c.execute(
            """CREATE TABLE manual_review_queue (
                id INTEGER PRIMARY KEY, entity_type TEXT NOT NULL, entity_id INTEGER,
                reason TEXT NOT NULL, detail TEXT, status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT DEFAULT (datetime('now')), resolved_at TEXT)"""
        )
    c.execute(
        """CREATE TABLE digimon_relation (
            id INTEGER PRIMARY KEY, from_digimon_id INTEGER, to_digimon_id INTEGER,
            relation_type TEXT, source TEXT, note TEXT)"""
    )

    c.execute("INSERT INTO digimon(id, canonical_slug, name_en, name_zh_cn, level, attribute) "
              "VALUES(1,'agumon','Agumon','亚古兽','child','vaccine')")
    c.execute("INSERT INTO digimon_alias(digimon_id, alias, language, alias_type) VALUES(1,'Agu','en','official')")
    c.execute("INSERT INTO snapshot(snapshot_date, official_count, extended_count, total_count) VALUES('2026-01-01',1,0,1)")
    if ver < 2:
        c.execute("INSERT INTO data_conflict(entity_type, entity_id, field, source_a, value_a, source_b, value_b) "
                  "VALUES('digimon',1,'level','dapi','child','official','adult')")
    else:
        c.execute("INSERT INTO data_conflict(entity_type, entity_id, field, source_a, value_a, source_b, value_b) "
                  "VALUES('digimon',1,'level','dapi','child','official','adult')")
    c.execute("INSERT INTO digimon_relation(from_digimon_id, to_digimon_id, relation_type) VALUES(1, 1, 'same_species')")
    if ver >= 3:
        c.execute("INSERT INTO source_sync(source, run_id, status, records, content_hash) "
                  "VALUES('dapi','run-1','ok',1,'h-old')")
    if ver >= 4:
        c.execute("INSERT INTO field_coverage(digimon_id, field, status, sources) VALUES(1,'en','present','dapi')")
    if ver >= 5:
        c.execute("INSERT INTO digimon_image(digimon_id, image_type, remote_url, download_status) "
                  "VALUES(1,'main_image','https://digi-api.com/a.png','pending')")
    if ver >= 6:
        c.execute("INSERT INTO sync_run(run_id, status, sources, snapshot_date) VALUES('run-1','ok','dapi','2026-01-01')")
    if ver >= 7:
        c.execute("INSERT INTO provenance(entity_type, entity_id, field, source, value_hash, run_id) "
                  "VALUES('digimon',1,'level','dapi','h1','run-1')")
    else:
        c.execute("INSERT INTO provenance(entity_type, entity_id, field, source, value_hash) "
                  "VALUES('digimon',1,'level','dapi','h1')")
    c.execute("INSERT INTO manual_review_queue(entity_type, reason, status) VALUES('digimon','needs review','open')")
    c.execute(f"PRAGMA user_version = {ver}")
    c.commit()
    c.close()


@pytest.mark.parametrize("start_ver", list(range(0, 9)))
def test_each_real_historical_schema_upgrades_preserving_history(tmp_path, start_ver):
    db = tmp_path / f"hist-v{start_ver}.sqlite"
    _legacy_old_schema_db(db, start_ver)
    conn = sqlite3.connect(db)
    try:
        schema.create_schema(conn)
    finally:
        conn.close()
    c = sqlite3.connect(db)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
        assert c.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM digimon_alias").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM data_conflict").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM snapshot").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM digimon_relation").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM provenance").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM manual_review_queue").fetchone()[0] == 1
        # all later columns/tables exist
        prov_cols = {r[1] for r in c.execute("PRAGMA table_info(provenance)")}
        assert {"run_id"} <= prov_cols
        mq_cols = {r[1] for r in c.execute("PRAGMA table_info(manual_review_queue)")}
        assert {"run_id", "note", "fingerprint"} <= mq_cols
        if start_ver >= 3:
            row = c.execute("SELECT source, run_id, records FROM source_sync").fetchone()
            assert tuple(row) == ("dapi", "run-1", 1)
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "source_sync_old" not in names
        assert {"field_coverage", "digimon_image", "sync_run"} <= names
        # migration backup exists and validates for populated historical DBs
        backup = tmp_path / f"hist-v{start_ver}.sqlite.pre-migrate-v{start_ver}.sqlite"
        if start_ver < schema.SCHEMA_VERSION:
            assert backup.exists()
            b = sqlite3.connect(backup)
            try:
                assert b.execute("PRAGMA user_version").fetchone()[0] == start_ver
                assert b.execute("SELECT COUNT(*) FROM digimon").fetchone()[0] == 1
            finally:
                b.close()
    finally:
        c.close()
