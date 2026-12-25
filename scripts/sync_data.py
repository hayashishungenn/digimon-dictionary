"""sync-data: full data pipeline entrypoint.

FETCH -> RAW SNAPSHOT -> PARSE -> NORMALIZE -> ENTITY MATCHING -> MERGE
       -> VALIDATION -> REPORTS -> DATABASE

Fail-safe design (T1):
- Every run writes into a temporary *candidate* SQLite database
  (`<db>.candidate.sqlite`); the live `data/digidex.sqlite` is never modified
  in place.
- The candidate is published to the live DB with a single atomic ``os.replace``
  only after (a) every required source fetched successfully and completely,
  (b) validation reports no errors, and (c) all SQLite connections are closed.
- Any fetch / parse / match / merge / validation failure leaves the live
  database byte-for-byte unchanged and exits non-zero.
- ``--partial-ok`` (running a source subset) builds a partial candidate +
  report but does NOT publish it unless ``--publish-partial`` is given.

Usage:
    uv run python scripts/sync_data.py [--sources dapi,official,wikimon,digimons_net]
                                       [--force] [--skip-validation] [--partial-ok]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from pipeline.core.config import DB_PATH, REPORTS_DIR
from pipeline.core.lock import SyncLockError, db_lock_path, sync_lock
from pipeline.core.manifest import build_manifest, manifest_path_for, read_manifest, write_manifest
from pipeline.core.request import Fetcher
from pipeline.core.schema import (
    SCHEMA_VERSION,
    checkpoint_and_close,
    cleanup_db_files,
    cleanup_sidecars,
    connect,
    connect_readonly,
    create_schema,
    verify_integrity,
    verify_publishable_database,
    write_uri,
)
from pipeline.core.sync_state import SyncState
from pipeline.matching.matcher import Matcher
from pipeline.merge.resolver import EvolutionResolver
from pipeline.merge.store import CanonicalStore

logger = logging.getLogger("sync_data")

ALL_SOURCES = ["dapi", "official", "wikimon", "digimons_net", "digidb"]

# Order matters for entity matching: dapi (backbone, en names) -> digimons_net
# (adds ja/zh names) -> official (official en names often use dub forms, so
# they resolve by ja once digimons_net has seeded it) -> wikimon -> digidb.
INGEST_ORDER = ["dapi", "digimons_net", "official", "wikimon", "digidb"]


def make_fetcher(cache_dir: Path | None = None, force: bool = False) -> Fetcher:
    return Fetcher(
        rate_per_second=1.0,
        max_concurrency=2,
        cache_dir=cache_dir,
        force=force,
    )


def load_source(name: str):
    if name == "dapi":
        from pipeline.sources.dapi import DapiAdapter

        return DapiAdapter()
    if name == "official":
        from pipeline.sources.official import OfficialAdapter

        return OfficialAdapter()
    if name == "wikimon":
        from pipeline.sources.wikimon import WikimonAdapter

        return WikimonAdapter()
    if name == "digimons_net":
        from pipeline.sources.digimons_net import DigimonsNetAdapter

        return DigimonsNetAdapter()
    if name == "digidb":
        from pipeline.sources.digidb import DigiDbAdapter

        return DigiDbAdapter()
    raise ValueError(f"unknown source: {name}")


def _resolve_db_path() -> Path:
    """The DB to build/publish. DIGIDEX_DB lets tests target a fixture path."""
    return Path(os.environ.get("DIGIDEX_DB", str(DB_PATH)))


def _load_fan_aliases(conn) -> None:
    """Register curated Chinese fan abbreviations (spec §7 / §35)."""
    import json

    from pipeline.core.config import ROOT

    path = ROOT / "pipeline" / "sources" / "manual_aliases.json"
    if not path.exists():
        return
    data = json.loads(path.read_text("utf-8"))
    by_slug = {r["canonical_slug"]: r["id"] for r in conn.execute("SELECT id, canonical_slug FROM digimon")}
    added = 0
    for item in data.get("aliases", []):
        digimon_id = by_slug.get(item["canonical_slug"])
        if digimon_id is None:
            continue
        cur = conn.execute(
            """INSERT OR IGNORE INTO digimon_alias
               (digimon_id, alias, language, alias_type, source, verified)
               VALUES(?,?,?,?,?,?)""",
            [digimon_id, item["alias"], "zh_cn", "fan_translation", "manual", 0],
        )
        added += cur.rowcount
    if added:
        logger.info("registered %d fan aliases", added)
    conn.commit()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha256(path: Path) -> str | None:
    """SHA-256 of a file (None when unreadable/absent) — used by the manifest."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _count_existing(db_path: Path) -> int:
    """Digimon count in the live DB; an existing but unreadable formal DB raises
    (never silently treated as 0 and overwritten by a new candidate)."""
    if not db_path.exists():
        return 0
    try:
        conn = connect_readonly(db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"existing database {db_path} cannot be opened/read ({exc}); refusing to "
            "continue with a candidate that could overwrite it"
        ) from exc


def _clear_http_cache(cache_dir: Path, parent: Path) -> bool:
    """Delete only the repo-internal HTTP cache under `parent`.

    ``--force`` must never remove an arbitrary/unvalidated path (T1.6): we
    resolve the cache dir and refuse to touch anything outside the data dir.
    """
    if not cache_dir.exists():
        return True
    try:
        resolved = cache_dir.resolve()
        parent_resolved = parent.resolve()
    except OSError:
        logger.error("force: cannot resolve cache path %s; refusing to remove", cache_dir)
        return False
    if not str(resolved).startswith(str(parent_resolved) + os.sep):
        logger.error("force: refusing to remove cache dir outside %s: %s", parent, cache_dir)
        return False
    shutil.rmtree(cache_dir)
    logger.info("force: cleared HTTP cache %s", cache_dir)
    return True


def _records_hash(records: list) -> str:
    """Full normalized-payload hash (T4.2): any field change forces a re-merge."""
    from pipeline.core.models import records_payload_hash

    return records_payload_hash(records)


def _fetch_sources(sources: list[str], fetcher: Fetcher, force: bool,
                   state: SyncState, loader, persist_raw: bool = True,
                   ) -> tuple[dict[str, list], dict[str, Exception], dict[str, dict]]:
    """Fetch each requested source.

    Returns ``(records_by_source, failures, source_stats)`` with the two source
    maps mutually exclusive. Raw offline-rebuild inputs are only persisted when
    ALL requested sources succeeded (a partial failure must not overwrite the
    previous complete batch).
    """
    records_by_source: dict[str, list] = {}
    failures: dict[str, Exception] = {}
    source_stats: dict[str, dict] = {}
    for name in INGEST_ORDER:
        if name not in sources:
            continue
        logger.info("=== fetching source: %s ===", name)
        started = _now()
        try:
            adapter = loader(name)
            records = adapter.fetch(fetcher, force=force)
            report = getattr(adapter, "fetch_report", None) or {}
            raw_completeness = report.get("raw_completeness")
            expected = report.get("expected_count")
            complete = bool(raw_completeness) if raw_completeness is not None else True
            prev = state.previous_records(name)
            if not records and prev > 0:
                raise RuntimeError(
                    f"source {name} returned empty but previously had {prev} records "
                    f"(possible site change / failed pagination)"
                )
            if raw_completeness is None and expected is not None:
                try:
                    exp_int = int(expected)
                except (TypeError, ValueError):
                    exp_int = -1
                if exp_int != len(records):
                    raise RuntimeError(
                        f"source {name} raw_completeness missing and parsed "
                        f"{len(records)} != expected {expected}; refusing to publish"
                    )
            if not complete:
                raise RuntimeError(
                    f"source {name} fetch was incomplete (parsed {len(records)}, "
                    f"expected {expected or '?'}); refusing to publish"
                )
            digest = _records_hash(records)  # may raise before recording success
            records_by_source[name] = records
            source_stats[name] = {
                "started_at": started,
                "payload_hash": digest,
                "raw_completeness": 1 if complete else 0,
                "parsed": len(records),
                "failed": 0,
                "expected_count": expected,
            }
            logger.info("%s: %d records (hash %s)", name, len(records), digest)
        except Exception as exc:  # noqa: BLE001
            # keep maps mutually exclusive even if a failure occurs after fetch
            records_by_source.pop(name, None)
            failures[name] = exc
            source_stats[name] = {"started_at": started, "raw_completeness": False,
                                  "parsed": 0, "failed": 1}
            logger.error("source %s failed: %s", name, exc)

    if persist_raw:
        if failures:
            logger.warning(
                "raw records not updated because source(s) failed: %s "
                "(previous complete offline batch preserved)", sorted(failures)
            )
        else:
            from pipeline.sources.base import save_records

            for name, records in records_by_source.items():
                try:
                    save_records(name, records)
                except OSError as exc:  # raw retention must not kill the sync
                    logger.warning("could not persist raw records for %s: %s", name, exc)
    return records_by_source, failures, source_stats


def _load_from_raw(sources: list[str]) -> tuple[dict[str, list], dict[str, Exception], dict[str, dict]]:
    """Rebuild candidate input from persisted raw records (offline, T4.6).

    Uses data/raw/<source>/records.json written by a previous real sync, so a
    candidate can be reproduced without re-visiting the network.
    """
    from pipeline.sources.base import load_records

    records_by_source: dict[str, list] = {}
    failures: dict[str, Exception] = {}
    source_stats: dict[str, dict] = {}
    for name in INGEST_ORDER:
        if name not in sources:
            continue
        records = load_records(name)
        if not records:
            failures[name] = RuntimeError(f"no persisted raw records for '{name}' (run a real sync first)")
            source_stats[name] = {"started_at": None, "raw_completeness": False, "parsed": 0, "failed": 1}
            logger.error("from-raw: no records for %s", name)
            continue
        records_by_source[name] = records
        source_stats[name] = {
            "started_at": None,
            "payload_hash": _records_hash(records),
            "raw_completeness": True,
            "parsed": len(records),
            "failed": 0,
        }
        logger.info("from-raw: %s -> %d records", name, len(records))
    return records_by_source, failures, source_stats


def _write_source_sync(conn: sqlite3.Connection, run_id: str,
                       records_by_source: dict[str, list],
                       source_stats: dict[str, dict],
                       failures: dict[str, Exception],
                       *, partial: bool = False, note: str | None = None,
                       started_at: str | None = None,
                       snapshot_date: str | None = None) -> None:
    """Record every source's real status for this run, preserving history (P1-1).

    source_sync is keyed by (source, run_id), so each run appends new rows
    instead of overwriting — a specific version can be reconstructed and
    audited. A `sync_run` row carries the run-level metadata using the SAME
    run_id and the run's actual started_at / finished_at / snapshot_date
    (S0-1: `sync_run.started_at` must not be empty).
    """
    finished = _now()
    run_status = "failed" if failures else ("partial" if partial else "ok")
    conn.execute(
        """INSERT OR REPLACE INTO sync_run(run_id, started_at, finished_at, status, sources, note, snapshot_date)
           VALUES(?,?,?,?,?,?,?)""",
        [run_id, started_at, finished, run_status,
         ",".join(sorted(set(records_by_source) | set(failures))), note,
         snapshot_date or _now()[:10]],
    )
    for name, records in records_by_source.items():
        if name in failures:
            continue  # write each source's failure status exactly once
        st = source_stats.get(name, {})
        digest = st.get("payload_hash") or _records_hash(records)
        conn.execute(
            """INSERT INTO source_sync
               (source, run_id, last_seen_at, started_at, finished_at, status,
                records, parsed_count, failed_count, raw_completeness,
                content_hash, payload_hash, error_summary)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [name, run_id, _now(), st.get("started_at"), finished, "ok",
             len(records), st.get("parsed", len(records)), st.get("failed", 0),
             1 if st.get("raw_completeness", True) else 0, digest, digest, None],
        )
    for name, exc in failures.items():
        st = source_stats.get(name, {})
        conn.execute(
            """INSERT INTO source_sync
               (source, run_id, started_at, finished_at, status,
                records, parsed_count, failed_count, raw_completeness,
                content_hash, payload_hash, error_summary)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            [name, run_id, st.get("started_at"), finished, "failed",
             0, st.get("parsed", 0), st.get("failed", 1), 0, None, None, str(exc)],
        )
    conn.commit()


def _build_db(conn: sqlite3.Connection, records_by_source: dict[str, list],
              sources: list[str], *, partial: bool, run_id: str | None = None,
              source_stats: dict[str, dict] | None = None,
              failures: dict[str, Exception] | None = None,
              started_at: str | None = None) -> str | None:
    """MATCH + MERGE + edges + relations + game stats + snapshot on `conn`.

    `conn` is a candidate database; every destructive step is safe because the
    live DB is never touched. Returns the snapshot_date the run recorded (used
    to keep sync_run / publish manifest consistent with the snapshot row).
    """
    matcher = Matcher()
    order = [s for s in ["dapi", "digimons_net", "official", "wikimon"] if s in records_by_source]
    for name in order:
        for rec in records_by_source[name]:
            matcher.add(rec)
    logger.info("entities: %d (review: %d)", len(matcher.entities), len(matcher.review_queue))

    conn.execute("DELETE FROM digimon")
    conn.commit()
    store = CanonicalStore(conn, run_id=run_id or "?")
    for _slug, entity in matcher.entities.items():
        store.upsert_entity(entity)
    store.commit()
    logger.info("digimon rows written")

    conn.execute("DELETE FROM evolution_edge")
    conn.execute("DELETE FROM digimon_relation")
    conn.commit()
    resolver = EvolutionResolver(conn)
    edge_count = 0
    rel_count = 0
    unknown_edges = 0
    self_edges = 0
    unknown_rels = 0
    for slug, entity in matcher.entities.items():
        edge_stats = resolver.add_edges_for_entity(entity)
        edge_count += edge_stats["edges"]
        if edge_stats["unknown"]:
            unknown_edges += len(edge_stats["unknown"])
            store.queue_review(
                "edge", None, f"unresolved evolution target(s) for {slug}",
                {"canonical_slug": slug,
                 "unresolved": [{"source": s, "source_id": sid, "ref": r}
                                for s, sid, r in edge_stats["unknown"]]},
            )
        if edge_stats["self"]:
            self_edges += len(edge_stats["self"])
            store.queue_review(
                "edge", None, f"self-evolution reference(s) for {slug}",
                {"canonical_slug": slug,
                 "self": [{"source": s, "source_id": sid, "ref": r}
                          for s, sid, r in edge_stats["self"]]},
            )
        rel_stats = resolver.add_relations_for_entity(entity)
        rel_count += rel_stats["relations"]
        if rel_stats["unknown"]:
            unknown_rels += len(rel_stats["unknown"])
            store.queue_review(
                "relation", None, f"unresolved relation target(s) for {slug}",
                {"canonical_slug": slug,
                 "unresolved": [{"source": s, "source_id": sid, "ref": r}
                                for s, sid, r in rel_stats["unknown"]]},
            )
    conn.commit()
    logger.info(
        "evolution edges: %d, relations: %d (unresolved: %d edge + %d relation targets, %d self-edges)",
        edge_count, rel_count, unknown_edges, unknown_rels, self_edges,
    )

    from pipeline.merge.relations import infer_relations

    rel_inferred = infer_relations(conn)
    if rel_inferred:
        logger.info("inferred related-form relations: %d", rel_inferred)

    _load_fan_aliases(conn)

    if "digidb" in records_by_source:
        from pipeline.sources.digidb import import_game_stats

        import_game_stats(conn, records_by_source["digidb"])
        logger.info("game stats imported (game: cyber-sleuth)")

    for item in matcher.review_queue:
        store.queue_review("digimon", None, item["reason"], item)
    # Ambiguous records are quarantined by Matcher (never in entities), so
    # there is no needs_review entity to re-queue here; the review_queue
    # items above carry the fingerprint that suppresses regeneration.
    store.commit()

    store.rebuild_fts()
    notes = f"sources={','.join(sources)}"
    if partial:
        notes += " partial=true"
    snap = store.write_snapshot(notes=notes)
    snap_date = conn.execute(
        "SELECT snapshot_date FROM snapshot ORDER BY id DESC LIMIT 1"
    ).fetchone()["snapshot_date"]
    logger.info("snapshot: %s (date %s)", snap, snap_date)
    conn.commit()

    # per-source sync status is queryable in the candidate (T4.1); history is
    # preserved per (source, run_id) with a sync_run row (P1-1). sync_run uses
    # the run's real started_at and the snapshot's date (S0-1).
    _write_source_sync(conn, run_id or "?", records_by_source, source_stats or {},
                       failures or {}, partial=partial,
                       note=f"build of sources={sources}",
                       started_at=started_at, snapshot_date=snap_date)
    return snap_date


def _preserve_review_history(db_path: Path, conn: sqlite3.Connection) -> None:
    """Carry resolved/wontfix review items from the live DB into the candidate.

    The candidate rebuilds the queue from current data, but human decisions
    (resolved/wontfix) must persist across syncs (they are not regenerated).
    Open items are always regenerated, so only resolved/wontfix are copied.
    Also carries the reviewer's `note` + `run_id` so a resolution explanation
    is never lost on a rebuild (S1-1); column-aware for pre-v8 DBs.
    """
    if not db_path.exists():
        return
    try:
        old = connect_readonly(db_path)
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"cannot open existing database {db_path} to preserve review history: {exc}"
        ) from exc
    try:
        old_tables = {r[0] for r in old.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        if "manual_review_queue" not in old_tables:
            return
        old_cols = {r[1] for r in old.execute("PRAGMA table_info(manual_review_queue)")}
        cols = ["entity_type", "entity_id", "reason", "detail", "status", "resolved_at"]
        if "note" in old_cols:
            cols.append("note")
        if "run_id" in old_cols:
            cols.append("run_id")
        # P1 fingerprint: carry it so a wontfix/resolved item keeps suppressing
        # regeneration of the same problem in the candidate (the partial unique
        # index + INSERT OR IGNORE below handle the collision).
        if "fingerprint" in old_cols:
            cols.append("fingerprint")
        sel = ", ".join(cols)
        rows = old.execute(
            f"""SELECT {sel} FROM manual_review_queue
                WHERE status IN ('resolved','wontfix')"""
        ).fetchall()
        copied = 0
        replaced_open = 0
        for r in rows:
            fp = r["fingerprint"] if "fingerprint" in cols else None
            if fp:
                # The candidate rebuild re-queues the same problem as an open
                # row with the same stable fingerprint. Replace that regenerated
                # open row with the human-resolved record; otherwise INSERT OR
                # IGNORE silently drops the decision (fingerprint unique index)
                # and the item reopens without its note.
                cur = conn.execute(
                    "DELETE FROM manual_review_queue WHERE fingerprint=? AND status='open'",
                    [fp],
                )
                replaced_open += cur.rowcount
            cur = conn.execute(
                f"""INSERT OR IGNORE INTO manual_review_queue({sel})
                    VALUES({','.join('?' * len(cols))})""",
                [r[c] for c in cols],
            )
            copied += cur.rowcount
        if copied or replaced_open:
            conn.commit()
            logger.info(
                "preserved %d resolved/wontfix review items (%d regenerated open rows replaced)",
                copied, replaced_open,
            )
    finally:
        old.close()


def _preserve_sync_history(db_path: Path, conn: sqlite3.Connection) -> None:
    """Carry previous runs' source_sync/sync_run rows into the candidate (P1-1).

    The candidate is rebuilt from scratch each run, so without this every
    publish would start with an empty source_sync — the per-run history would
    never accumulate. Historical rows are immutable facts and are copied
    verbatim; the current run appends its own rows on top.
    """
    if not db_path.exists():
        return
    try:
        old = connect_readonly(db_path)
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"cannot open existing database {db_path} to preserve sync history: {exc}"
        ) from exc
    try:
        old_tables = {
            r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table, cols in (
            ("source_sync", ["source", "run_id", "source_updated_at", "last_seen_at",
                             "started_at", "finished_at", "status", "records",
                             "parsed_count", "failed_count", "raw_completeness",
                             "content_hash", "payload_hash", "error_summary"]),
            ("sync_run", ["run_id", "started_at", "finished_at", "status",
                          "sources", "note", "snapshot_date"]),
        ):
            if table not in old_tables:
                continue  # an older DB predates this table
            rows = old.execute(f"SELECT {','.join(cols)} FROM {table}").fetchall()
            if not rows:
                continue
            ph = ",".join("?" * len(cols))
            conn.executemany(
                f"INSERT OR IGNORE INTO {table}({','.join(cols)}) VALUES({ph})",
                [tuple(r[c] for c in cols) for r in rows],
            )
        conn.commit()
    finally:
        old.close()


def _target_sidecars(target: Path) -> dict[str, Path]:
    return {s: Path(str(target) + s) for s in ("-wal", "-shm", "-journal")}


def _target_fingerprint(target: Path) -> dict | None:
    """Object identity of the current target file (detects swaps/writes)."""
    if not target.exists() and not target.is_symlink():
        return None
    try:
        st = target.stat()
        sha = _sha256(target)
    except OSError as exc:
        raise RuntimeError(f"cannot fingerprint target database {target}: {exc}") from exc
    if sha is None:
        raise RuntimeError(f"cannot hash target database {target}")
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ino": getattr(st, "st_ino", None),
        "dev": getattr(st, "st_dev", None),
        "sha256": sha,
    }


def _quiesce_target_for_replace(target: Path) -> dict:
    """Prove `target` has no readers/writers or unhandled WAL/journal, or raise.

    Returns the target object fingerprint captured after quiescence; `_publish`
    re-checks it immediately before the atomic replace so a file swap/modify
    between the check and replace is refused. Never deletes target sidecars.
    """
    sidecars = _target_sidecars(target)
    if not target.exists():
        residual = [p.name for p in sidecars.values() if p.exists()]
        if residual:
            raise RuntimeError(
                f"target database is absent but sidecar files exist ({residual}); refusing to publish"
            )
        return {"absent": True}
    if target.is_symlink() or not target.is_file():
        raise RuntimeError(f"target database is not a regular file; refusing to publish: {target}")
    if sidecars["-journal"].exists():
        raise RuntimeError("target database has a journal file (hot/unhandled); refusing to publish")
    wal = sidecars["-wal"]
    if wal.exists() and wal.stat().st_size > 0:
        raise RuntimeError(
            f"target database has an unhandled WAL ({wal.stat().st_size} bytes); "
            "refusing to publish over it"
        )
    if not verify_integrity(target):
        raise RuntimeError("target database failed physical integrity check; refusing to publish")
    try:
        conn = sqlite3.connect(write_uri(target), uri=True, timeout=1.0)
        try:
            conn.execute("PRAGMA busy_timeout = 1000")
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            busy = int(row[0]) if row else -1
            if busy != 0:
                raise RuntimeError(
                    f"target database is busy (active readers/writers; checkpoint busy={busy})"
                )
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if user_version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"target schema version {user_version} is newer than this build "
                    f"({SCHEMA_VERSION}); refusing to publish over it"
                )
            if "source_sync_old" in tables:
                raise RuntimeError(
                    "target database has unresolved schema-migration residue "
                    "(source_sync_old); refusing to publish over it"
                )
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("COMMIT")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"target database is locked/busy; refusing to publish: {exc}") from exc
    remaining = [p.name for p in _target_sidecars(target).values() if p.exists()]
    if remaining:
        raise RuntimeError(
            f"target database still has sidecar files after quiesce ({remaining}); refusing to publish"
        )
    return _target_fingerprint(target) or {"absent": True}


def _publish(candidate: Path, target: Path) -> tuple[str, str]:
    """Atomically replace the live DB with the (checkpointed) candidate.

    Binds both objects: candidate identity is captured/verified, the target is
    quiesced with the existing writer lock held by the caller, its object
    fingerprint is re-checked immediately before ``os.replace``, and the
    replacement's post-write SHA-256 is returned for a final same-object check.
    Returns ``(expected_candidate_sha, actual_target_sha)``.
    """
    if any(p.exists() for p in _target_sidecars(candidate).values()):
        raise RuntimeError(f"candidate is not self-contained (sidecars present): {candidate}")
    if not verify_publishable_database(candidate):
        raise RuntimeError(f"candidate failed publishable database verification: {candidate}")
    try:
        candidate_sha = _sha256(candidate)
        candidate_size = candidate.stat().st_size
    except OSError as exc:
        raise RuntimeError(f"cannot fingerprint candidate database {candidate}: {exc}") from exc
    if not candidate_sha:
        raise RuntimeError(f"cannot hash candidate database: {candidate}")
    fingerprint = _quiesce_target_for_replace(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    current = _target_fingerprint(target) or {"absent": True}
    if current != fingerprint:
        raise RuntimeError(
            "target database changed between quiescence check and atomic replace; "
            "refusing to publish"
        )
    try:
        candidate_stat = candidate.stat()
        candidate_now = _sha256(candidate)
        if candidate_now != candidate_sha or candidate_stat.st_size != candidate_size:
            raise RuntimeError("candidate database changed before atomic replace; refusing")
        # Final self-contained/object checks immediately before os.replace:
        # candidate WAL/SHM/journal or a concurrent target change must abort.
        if any(p.exists() for p in _target_sidecars(candidate).values()):
            raise RuntimeError(
                "candidate acquired WAL/SHM/journal before atomic replace; refusing to publish"
            )
        if any(p.exists() for p in _target_sidecars(target).values()):
            raise RuntimeError(
                "target acquired WAL/SHM/journal before atomic replace; refusing to publish"
            )
        if fingerprint.get("absent"):
            if target.exists() or target.is_symlink():
                raise RuntimeError(
                    "target database appeared between quiescence check and atomic replace; "
                    "refusing to publish"
                )
        else:
            try:
                target_st = target.stat()
            except OSError as exc:
                raise RuntimeError(f"target disappeared before atomic replace: {exc}") from exc
            if target_st.st_ino != fingerprint.get("ino") \
                    or getattr(target_st, "st_dev", None) != fingerprint.get("dev") \
                    or target_st.st_size != fingerprint.get("size") \
                    or target_st.st_mtime_ns != fingerprint.get("mtime_ns"):
                raise RuntimeError(
                    "target database changed between quiescence check and atomic replace; "
                    "refusing to publish"
                )
        after_hash_stat = candidate.stat()
        if (after_hash_stat.st_size != candidate_stat.st_size
                or after_hash_stat.st_mtime_ns != candidate_stat.st_mtime_ns
                or any(p.exists() for p in _target_sidecars(candidate).values())):
            raise RuntimeError(
                "candidate database changed while verifying before atomic replace; refusing"
            )
    except OSError as exc:
        raise RuntimeError(f"candidate database unreadable before replace: {exc}") from exc
    os.replace(candidate, target)
    # main file moved; drop only the candidate's leftover sidecars (ours).
    # Cleanup failure is reported independently and never turns a successful
    # atomic publish into a false "DB unchanged" failure.
    try:
        cleanup_db_files(candidate)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "published target %s but candidate cleanup failed (%s); leftover "
            "candidate files may remain for manual cleanup", target, exc,
        )
    try:
        actual_sha = _sha256(target) or ""
    except OSError as exc:
        logger.error("published target %s could not be re-read: %s", target, exc)
        actual_sha = ""
    logger.info("published %s (atomic replace)", target)
    return candidate_sha, actual_sha


def _update_state(state: SyncState, records_by_source: dict[str, list],
                  sources: list[str], *, run_id: str | None = None,
                  snapshot_date: str | None = None) -> None:
    """Record per-source hashes/counts ONLY after a successful publish.

    The stored hash covers the full normalized payload, so "unchanged" can only
    mean the source content is genuinely identical (T4.2 / T4.3). Also records
    which run / snapshot produced this state so a future reconcile can confirm
    the state corresponds to the DB's latest run (S0-1).
    """
    for name, records in records_by_source.items():
        digest = _records_hash(records)
        state.set(name, content_hash=digest, payload_hash=digest,
                  last_seen_at=_now(), records=len(records))
    state.set("sync_data", sources=sources, run_id=run_id, snapshot_date=snapshot_date)


def _write_validation_report(db_path: Path, reports_dir: Path | None, skip: bool) -> dict | None:
    """Run validation on `db_path`, writing reports; return the report or None.

    Missing/corrupt authoritative JSON after validation is a ReportPublishError
    so the caller never publishes without valid quality evidence.
    """
    if skip:
        logger.info("validation skipped (--skip-validation)")
        return None
    from pipeline.validation.validator import run_and_write

    try:
        report = run_and_write(db_path, reports_dir=reports_dir)
    except OSError as exc:
        raise ReportPublishError(f"quality report could not be written: {exc}") from exc
    if not isinstance(report, dict) or not isinstance(report.get("issue_counts"), dict):
        raise ReportPublishError("validator returned an invalid report object")
    if reports_dir is not None:
        json_path = Path(reports_dir) / "data-quality.json"
        try:
            data = json.loads(json_path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise ReportPublishError(
                f"staged authoritative report missing or corrupt at {json_path}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise ReportPublishError(f"staged authoritative report is not an object: {json_path}")
    ic = report["issue_counts"]
    logger.info(
        "validation: %d errors, %d warnings, %d info",
        ic["error"], ic["warning"], ic["info"],
    )
    logger.info("reports -> %s", "data/reports/data-quality.{json,md}")
    return report


class ReportPublishError(Exception):
    """Raised when the authoritative JSON quality report cannot be promoted
    after the database was already published (P1-2). The DB is live; the staged
    reports are retained so the new report is recoverable."""


def _publish_reports(staging: Path, reports_dir: Path, db_sha256: str | None) -> bool:
    """Promote staged quality reports after publish with strict evidence checks.

    Missing/corrupt staging or authoritative JSON raises ReportPublishError and
    preserves old reports + staging. Markdown promotion remains nonfatal (JSON
    is authoritative); its staged copy is retained for recovery.
    """
    staging = Path(staging)
    reports_dir = Path(reports_dir)
    if not staging.is_dir():
        raise ReportPublishError(
            f"staged reports directory missing at {staging}; old reports preserved"
        )
    staged_json = staging / "data-quality.json"
    if not staged_json.is_file():
        raise ReportPublishError(
            f"authoritative staged report data-quality.json missing at {staged_json}; "
            "old reports preserved"
        )
    try:
        data = json.loads(staged_json.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise ReportPublishError(
            f"staged authoritative report is corrupt at {staged_json}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ReportPublishError(
            f"staged authoritative report is not a JSON object at {staged_json}"
        )
    if db_sha256:
        data["db_sha256"] = db_sha256
        rewritten = staged_json.with_name(staged_json.name + ".tmp")
        try:
            rewritten.write_text(
                json.dumps(data, indent=2, ensure_ascii=False), "utf-8"
            )
            os.replace(rewritten, staged_json)
        except OSError as exc:
            raise ReportPublishError(
                f"staged authoritative report could not be re-stamped: {exc} "
                f"(staged reports retained at {staging})"
            ) from exc
        finally:
            if rewritten.exists():
                try:
                    rewritten.unlink()
                except OSError:
                    pass
    try:
        reports_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ReportPublishError(
            f"reports directory could not be prepared at {reports_dir}: {exc}"
        ) from exc
    for name in ("data-quality.json", "data-quality.md"):
        staged = staging / name
        if not staged.exists():
            if name == "data-quality.json":
                raise ReportPublishError(
                    f"authoritative staged report missing at {staged}; old reports preserved"
                )
            continue
        target = reports_dir / name
        try:
            os.replace(staged, target)
        except OSError as exc:
            if name.endswith(".json"):
                raise ReportPublishError(
                    f"authoritative report {name} could not be promoted: {exc} "
                    f"(staged reports retained at {staging} for recovery)"
                ) from exc
            logger.warning(
                "Markdown report could not be promoted (%s); staged copy retained "
                "at %s for recovery — the JSON report is authoritative", exc, staged,
            )
            return False
    shutil.rmtree(staging, ignore_errors=True)
    return True


def _restamp_report_db_sha(report_path: Path, db_sha256: str | None) -> None:
    """Re-stamp the promoted report's db_sha256 after the image stage.

    Missing/corrupt report or write failure raises (caller marks the image stage
    failed and invalidates stale hashes).
    """
    if not db_sha256:
        raise ValueError("cannot re-stamp report without a database sha256")
    if not report_path.exists():
        raise OSError(f"authoritative quality report is missing: {report_path}")
    data = json.loads(report_path.read_text("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"authoritative quality report is not a JSON object: {report_path}")
    data["db_sha256"] = db_sha256
    tmp = report_path.with_name(
        f".{report_path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    )
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, report_path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def run(argv: list[str] | None = None, *, loader=None, reports_dir: Path | None = None) -> int:
    """Full sync entrypoint. `loader` is injectable for tests (defaults to
    the real `load_source`); `reports_dir` overrides where reports are written."""
    ap = argparse.ArgumentParser(description="DigiDex data sync pipeline")
    ap.add_argument(
        "--sources",
        default="dapi,official,digimons_net",
        help="comma-separated sources (default: dapi,official,digimons_net)",
    )
    ap.add_argument("--force", action="store_true", help="clear the HTTP cache and re-fetch")
    ap.add_argument("--skip-validation", action="store_true")
    ap.add_argument("--partial-ok", action="store_true",
                    help="allow a source subset against an already-populated database "
                         "(builds a partial candidate; does NOT publish unless --publish-partial)")
    ap.add_argument("--publish-partial", action="store_true",
                    help="explicitly publish a partial (source-subset) candidate, "
                         "marking the snapshot as partial")
    ap.add_argument("--images", action="store_true", help="also download images after sync")
    ap.add_argument("--from-raw", action="store_true",
                    help="rebuild from persisted data/raw/<source>/records.json (offline, no network)")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    sources = list(dict.fromkeys(s.strip() for s in args.sources.split(",") if s.strip()))
    if not sources:
        logger.error("no sources specified (--sources must name at least one source)")
        return 1
    missing = [s for s in sources if s not in ALL_SOURCES]
    if missing:
        logger.error("unknown sources: %s", missing)
        return 1
    if args.publish_partial and not args.partial_ok:
        logger.error(
            "--publish-partial is separate from --partial-ok: refusing to publish a "
            "partial snapshot without explicit partial authorization (--partial-ok)"
        )
        return 1

    db_path = _resolve_db_path()
    candidate = db_path.with_name(db_path.stem + ".candidate.sqlite")
    cache_dir = db_path.parent / ".http_cache"
    state = SyncState(db_path.parent / ".sync_state.json")

    started_at = _now()  # run-level start (sync_run.started_at, S0-1)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + f"-{os.getpid():x}"
    # only persist raw snapshots for the real loader (tests inject fake adapters)
    persist_raw = loader is None
    try:
        with sync_lock(db_lock_path(db_path)):
            return _run_locked(args, sources, db_path, candidate, cache_dir,
                               state, loader or load_source, reports_dir or REPORTS_DIR,
                               run_id, persist_raw, started_at)
    except SyncLockError as exc:
        logger.error("%s", exc)
        return 1


def _backfill_manifest(db_path: Path, state: SyncState, reports_dir: Path,
                       sources: list[str]) -> bool:
    """Write a publish manifest for an already-current legacy DB (no manifest).

    Strict evidence: run_id from state, sources from state/DB, actual DB schema
    version + snapshot date, DB hash, and a quality report whose db_sha256
    matches the DB. Never fabricates a current date/run id; returns False on
    failure so the caller cannot report success with missing/stale evidence.
    """
    mpath = manifest_path_for(db_path)
    if read_manifest(mpath) is not None:
        return True
    state_sync = state.get("sync_data") or {}
    run_id = state_sync.get("run_id")
    if not run_id:
        logger.error("cannot backfill publish manifest: state has no run_id")
        return False
    db_sha = _sha256(db_path)
    report_path = reports_dir / "data-quality.json"
    ok, reason = _report_matches_db(report_path, db_sha)
    if not ok:
        logger.error("cannot backfill publish manifest: %s", reason)
        return False
    latest_run = _db_latest_run_info(db_path)
    if latest_run is not None and latest_run.get("run_id") != run_id:
        logger.error(
            "cannot backfill publish manifest: database latest run_id=%s does not "
            "match state run_id=%s", latest_run.get("run_id"), run_id,
        )
        return False
    snap_date = state_sync.get("snapshot_date")
    schema_version = None
    try:
        conn = connect_readonly(db_path)
        try:
            schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            row = conn.execute(
                "SELECT snapshot_date FROM snapshot ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row and row["snapshot_date"]:
                snap_date = row["snapshot_date"]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.error("cannot backfill publish manifest: database unreadable: %s", exc)
        return False
    if not snap_date:
        logger.error("cannot backfill publish manifest: no database snapshot_date evidence")
        return False
    manifest_sources = [s for s in (state_sync.get("sources") or sources) if s]
    if not manifest_sources:
        logger.error("cannot backfill publish manifest: no source-set evidence")
        return False
    manifest = build_manifest(
        run_id=run_id,
        snapshot_date=snap_date,
        sources=manifest_sources,
        db_sha256=db_sha,
        report_sha256=_sha256(report_path),
        schema_version=schema_version,
        image_stage="unknown",
        is_incremental_baseline=True,
        state_committed=True,
        notes="backfilled (database predates manifest system)",
    )
    try:
        write_manifest(manifest, mpath)
        logger.info("backfilled publish manifest at %s", mpath)
        return True
    except OSError as exc:
        logger.error("could not backfill publish manifest: %s", exc)
        return False


def _mark_state_committed(db_path: Path, state: SyncState) -> bool:
    """Flip a prior publish manifest's state_committed to true after recovery.

    When a run reconciles state from the database (healing a "database published
    but state not committed" split), the split-recognition record in the
    manifest must be updated so the next run no longer sees a false split. Only
    touches the manifest when its run_id matches the run the state was
    reconciled from (S0-1).
    """
    from pipeline.core.manifest import manifest_path_for, read_manifest, write_manifest

    mpath = manifest_path_for(db_path)
    manifest = read_manifest(mpath)
    run_id = state.get("sync_data").get("run_id")
    if not manifest or not run_id or manifest.get("run_id") != run_id:
        return False
    if manifest.get("state_committed"):
        return True
    manifest["state_committed"] = True
    # propagate write failures: a silent False here used to look like the
    # normal "no manifest" legacy path and could report success with a stale draft.
    write_manifest(manifest, mpath)
    return True


def _db_latest_run_info(db_path: Path) -> dict | None:
    """Latest overall sync_run row of the live DB, or None if unavailable."""
    if not db_path.exists():
        return None
    try:
        conn = connect_readonly(db_path)
    except sqlite3.Error:
        return None
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        if "sync_run" not in tables:
            return None
        row = conn.execute(
            "SELECT run_id, status, sources, snapshot_date FROM sync_run "
            "WHERE status IN ('ok', 'partial') "
            "ORDER BY (started_at IS NULL), started_at DESC, run_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "status": row["status"],
            "sources": sorted({x for x in (row["sources"] or "").split(",") if x}),
            "snapshot_date": row["snapshot_date"],
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _report_matches_db(report_path: Path, db_sha: str | None) -> tuple[bool, str]:
    """Validate the quality report's bound database content hash."""
    if not db_sha:
        return False, "database sha unavailable"
    if not report_path.exists():
        return False, f"quality report missing: {report_path}"
    try:
        data = json.loads(report_path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"quality report unreadable ({report_path}): {exc}"
    if not isinstance(data, dict):
        return False, f"quality report is not a JSON object: {report_path}"
    if data.get("db_sha256") != db_sha:
        return False, (
            f"quality report db_sha256={data.get('db_sha256')!r} does not match "
            f"database sha {db_sha!r} (residual/stale report is not valid evidence)"
        )
    return True, ""


def _verify_recovery_evidence(db_path: Path, state: SyncState,
                              reports_dir: Path) -> bool:
    """Verify report/state/manifest/DB all describe the same run, sources,
    snapshot date and content hash."""
    sync_data = state.get("sync_data") or {}
    run_id = sync_data.get("run_id")
    state_sources = sorted(sync_data.get("sources") or [])
    state_snapshot = sync_data.get("snapshot_date")
    if not run_id:
        logger.error("recovery evidence: state has no run_id; refusing")
        return False
    latest = _db_latest_run_info(db_path)
    if latest is None or latest["run_id"] != run_id:
        logger.error(
            "recovery evidence: state run_id=%s does not match database latest run %s",
            run_id, latest["run_id"] if latest else None,
        )
        return False
    if latest["status"] != "ok" or latest["sources"] != state_sources:
        logger.error(
            "recovery evidence: database latest run %s (status=%s, sources=%s) does not "
            "describe the reconciled state (sources=%s)",
            run_id, latest["status"], latest["sources"], state_sources,
        )
        return False
    db_snapshot = latest.get("snapshot_date")
    if not isinstance(db_snapshot, str) or not db_snapshot:
        logger.error("recovery evidence: database latest run has no snapshot_date; refusing")
        return False
    if state_snapshot != db_snapshot:
        logger.error(
            "recovery evidence: state snapshot_date=%r does not match database run %r",
            state_snapshot, db_snapshot,
        )
        return False
    db_sha = _sha256(db_path)
    report_path = reports_dir / "data-quality.json"
    ok, reason = _report_matches_db(report_path, db_sha)
    if not ok:
        logger.error("recovery evidence: %s; refusing", reason)
        return False
    mpath = manifest_path_for(db_path)
    manifest = read_manifest(mpath)
    if manifest is not None:
        if manifest.get("run_id") != run_id:
            logger.error(
                "recovery evidence: publish manifest run_id=%s does not match "
                "recovered run %s (residual manifest is not valid evidence); refusing",
                manifest.get("run_id"), run_id,
            )
            return False
        if not db_sha or manifest.get("database_sha256") != db_sha:
            logger.error(
                "recovery evidence: publish manifest database_sha256 does not match "
                "database content hash; refusing"
            )
            return False
        if manifest.get("state_committed") is not True:
            logger.error(
                "recovery evidence: publish manifest for run %s is not committed; refusing",
                run_id,
            )
            return False
        manifest_sources = manifest.get("sources")
        if not isinstance(manifest_sources, list) or sorted(
            str(x) for x in manifest_sources
        ) != state_sources:
            logger.error(
                "recovery evidence: publish manifest sources %r do not match "
                "DB/state sources %r; refusing", manifest_sources, state_sources,
            )
            return False
        if manifest.get("snapshot_date") != db_snapshot:
            logger.error(
                "recovery evidence: publish manifest snapshot_date=%r does not match "
                "DB/state snapshot_date=%r; refusing",
                manifest.get("snapshot_date"), db_snapshot,
            )
            return False
        recorded = manifest.get("report_sha256")
        report_sha = _sha256(report_path)
        if not recorded or not report_sha or recorded != report_sha:
            logger.error(
                "recovery evidence: publish manifest report_sha256 does not match "
                "the report describing this database; refusing"
            )
            return False
    return True


def _recover_uncommitted_publish(db_path: Path, state: SyncState,
                                 reports_dir: Path) -> int | None:
    """Reconcile a publish whose draft manifest still says state_committed=false.

    The manifest beside the target database is the durable split record, so it
    is honoured even when `.sync_state.json` still carries an older run's
    sources/hashes (a failed ``state.save()`` leaves the previous state file
    intact). Recovery proceeds only after verifying the manifest against the
    database's current run: same run id, complete ``ok`` status, matching
    source set, matching snapshot date, matching database/report digests. Then
    the reconciled state is saved first and the same manifest is rewritten as
    committed and an incremental baseline, preserving its image_stage. Any
    mismatch or partial run refuses (returns 1) and leaves state, manifest and
    database untouched.

    Returns 1 when the run must stop; None to continue (recovered, or nothing
    to recover for this database).
    """
    mpath = manifest_path_for(db_path)
    manifest = read_manifest(mpath)
    if not isinstance(manifest, dict) or manifest.get("state_committed") is not False:
        return None  # no manifest (legacy/backfill paths) or already committed
    if not db_path.exists():
        logger.error(
            "publish manifest at %s records state_committed=false but the "
            "database %s is missing; refusing to guess", mpath, db_path,
        )
        return 1
    expected_run = manifest.get("run_id")
    if not expected_run:
        logger.error(
            "publish manifest at %s records state_committed=false without a "
            "run_id; manual inspection required", mpath,
        )
        return 1
    try:
        conn = connect_readonly(db_path)
    except sqlite3.Error as exc:
        logger.error("recovery: cannot open %s read-only: %s", db_path, exc)
        return 1
    try:
        latest = conn.execute(
            """SELECT run_id, status, sources, snapshot_date FROM sync_run
               ORDER BY (started_at IS NULL), started_at DESC, run_id DESC LIMIT 1"""
        ).fetchone()
        run_rows = conn.execute(
            """SELECT source, status FROM source_sync WHERE run_id = ?""",
            [expected_run],
        ).fetchall()
    except sqlite3.Error as exc:
        logger.error("recovery: cannot read sync history from %s: %s", db_path, exc)
        return 1
    finally:
        conn.close()
    if latest is None or latest["run_id"] != expected_run:
        logger.error(
            "publish manifest run_id=%s does not match the database's latest "
            "run %s; refusing to reconcile (state and manifest unchanged)",
            expected_run, latest["run_id"] if latest is not None else None,
        )
        return 1
    if latest["status"] != "ok":
        logger.error(
            "publish run %s has status=%s in the database (not a complete "
            "publish); refusing to mark it as an incremental baseline "
            "(state and manifest unchanged)",
            expected_run, latest["status"],
        )
        return 1
    if manifest.get("notes") == "partial":
        logger.error(
            "publish manifest for run %s is marked partial; refusing to mark "
            "it as an incremental baseline (state and manifest unchanged)",
            expected_run,
        )
        return 1
    db_sources = sorted({s for s in (latest["sources"] or "").split(",") if s})
    manifest_sources = sorted({str(s) for s in (manifest.get("sources") or []) if s})
    if not manifest_sources or db_sources != manifest_sources:
        logger.error(
            "publish manifest sources %s do not match database run sources %s "
            "for run %s; refusing to reconcile",
            manifest_sources, db_sources, expected_run,
        )
        return 1
    row_sources = sorted(r["source"] for r in run_rows)
    if row_sources != db_sources or any(r["status"] != "ok" for r in run_rows):
        logger.error(
            "source_sync rows %s do not describe a complete publish of sources "
            "%s for run %s; refusing to reconcile",
            row_sources, db_sources, expected_run,
        )
        return 1
    if manifest.get("snapshot_date") != latest["snapshot_date"]:
        logger.error(
            "publish manifest snapshot_date=%s does not match the database "
            "run snapshot_date=%s for run %s; refusing to reconcile",
            manifest.get("snapshot_date"), latest["snapshot_date"], expected_run,
        )
        return 1
    db_sha = _sha256(db_path)
    if not manifest.get("database_sha256") or manifest["database_sha256"] != db_sha:
        logger.error(
            "publish manifest database_sha256 does not match %s; evidence is "
            "insufficient for recovery (state and manifest unchanged)", db_path,
        )
        return 1
    report_path = reports_dir / "data-quality.json"
    if "report_sha256" not in manifest:
        logger.error(
            "publish manifest is missing report_sha256 evidence; refusing recovery "
            "(state and manifest unchanged)"
        )
        return 1
    recorded_report_sha = manifest.get("report_sha256")
    if recorded_report_sha is not None:
        if not isinstance(recorded_report_sha, str) or not recorded_report_sha:
            logger.error(
                "publish manifest report_sha256 must be a non-empty digest or null; "
                "refusing recovery (state and manifest unchanged)"
            )
            return 1
        report_sha = _sha256(report_path)
        if report_sha is None or recorded_report_sha != report_sha:
            logger.error(
                "publish manifest report_sha256 does not match %s; evidence is "
                "insufficient for recovery (state and manifest unchanged)", report_path,
            )
            return 1
        ok, reason = _report_matches_db(report_path, db_sha)
        if not ok:
            logger.error(
                "publish manifest report_sha256 matches a residual/stale report: %s; "
                "evidence is insufficient for recovery (state and manifest unchanged)",
                reason,
            )
            return 1
    if not state.reconcile_from_db(db_path, allow_draft=True):
        logger.error(
            "recovery: reconcile_from_db(%s) failed for run %s; state and "
            "manifest unchanged", db_path, expected_run,
        )
        return 1
    recovered_sources = sorted(state.get("sync_data").get("sources") or [])
    if state.get("sync_data").get("run_id") != expected_run or recovered_sources != db_sources:
        logger.error(
            "recovery: reconciled state (run %s, sources %s) does not match "
            "publish run %s / sources %s; refusing to persist",
            state.get("sync_data").get("run_id"), recovered_sources,
            expected_run, db_sources,
        )
        return 1
    try:
        state.save()
    except OSError as exc:
        logger.error(
            "recovery: state for publish run %s could not be saved (%s); the "
            "manifest stays state_committed=false — re-run sync_data.py to retry",
            expected_run, exc,
        )
        return 1
    recovered_manifest = dict(manifest)
    recovered_manifest["state_committed"] = True
    recovered_manifest["is_incremental_baseline"] = True
    if recorded_report_sha is None:
        # Draft manifest written when quality-report promotion failed after the
        # DB publish: regenerate the report from the (already validated and
        # published) database, then record its fingerprint.
        try:
            from pipeline.validation.validator import run_and_write

            run_and_write(db_path, reports_dir=reports_dir)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "recovery: state saved but the quality report could not be regenerated "
                "(%s); manifest stays state_committed=false — re-run sync_data.py to retry",
                exc,
            )
            return 1
        new_report_sha = _sha256(report_path)
        if new_report_sha is None:
            logger.error(
                "recovery: regenerated quality report missing at %s; manifest stays "
                "state_committed=false", report_path,
            )
            return 1
        ok, reason = _report_matches_db(report_path, db_sha)
        if not ok:
            logger.error(
                "recovery: regenerated quality report does not describe the published "
                "database (%s); manifest stays state_committed=false", reason,
            )
            return 1
        recovered_manifest["report_sha256"] = new_report_sha
    try:
        write_manifest(recovered_manifest, mpath)
    except OSError as exc:
        logger.error(
            "recovery: state was saved from the database, but the publish "
            "manifest could not be marked committed (%s); it stays "
            "state_committed=false — re-run sync_data.py to retry", exc,
        )
        return 1
    logger.info(
        "recovered publish run %s from the database (state_committed=true, "
        "incremental baseline; image_stage=%s preserved)",
        expected_run, recovered_manifest.get("image_stage"),
    )
    return None


def _run_locked(args, sources: list[str], db_path: Path, candidate: Path,
                cache_dir: Path, state: SyncState, loader, reports_dir: Path,
                run_id: str, persist_raw: bool, started_at: str) -> int:
    # --- guard: running a source subset that EXCLUDES a previously-ingested
    # source would wipe that source's derived rows from the published DB.
    try:
        existing = _count_existing(db_path)
    except Exception as exc:  # noqa: BLE001
        logger.error("cannot read existing database; refusing to sync: %s", exc)
        return 1
    # P-1a: a draft publish manifest (state_committed=false) is the durable
    # split record. Honour it BEFORE the source-set guard, fetch and incremental
    # no-op comparison: a failed state.save() leaves the PREVIOUS
    # .sync_state.json (with older sources/hashes) on disk, so the no-op check
    # could otherwise trust that stale baseline (or overwrite the manifest).
    recovery = _recover_uncommitted_publish(db_path, state, reports_dir)
    if recovery is not None:
        return recovery
    # Recovery from "database published but state not committed" (S0-1): the
    # live DB has a real snapshot but .sync_state.json knows no source set, so
    # rebuild the incremental markers from the DB's latest successful run and
    # persist them. This is what makes a publish whose state save failed (or a
    # killed process between publish and state save) recoverable on the next run.
    if existing > 0:
        sync_meta = state.get("sync_data") or {}
        known_sources = sync_meta.get("sources") or []
        latest_db = _db_latest_run_info(db_path)
        state_run = sync_meta.get("run_id")
        needs_reconcile = (not known_sources) or (
            latest_db is not None and latest_db["run_id"] != state_run
        )
        if needs_reconcile:
            if not state.reconcile_from_db(db_path):
                logger.error(
                    "database has %d digimon but its source set/latest successful run "
                    "cannot be recovered from source_sync/sync_run; refusing to "
                    "continue because rebuilding would overwrite or drop existing "
                    "data (live DB/state/manifest unchanged)",
                    existing,
                )
                return 1
            reconciled = state.get("sync_data") or {}
            if not reconciled.get("sources") or not reconciled.get("run_id"):
                logger.error(
                    "recovered state has no usable source set/run_id; refusing to "
                    "continue (state unchanged)"
                )
                return 1
            if not _verify_recovery_evidence(db_path, state, reports_dir):
                logger.error(
                    "recovery evidence is inconsistent (report/state/manifest/DB must "
                    "describe the same run_id and content hash); state/manifest unchanged"
                )
                return 1
            try:
                state.save()
            except OSError as exc:
                logger.error(
                    "could not persist reconciled sync state: %s; refusing to "
                    "continue while the recovery is not durable", exc,
                )
                return 1
            try:
                marked = _mark_state_committed(db_path, state)
            except OSError as exc:
                logger.error(
                    "could not mark publish manifest state_committed after recovery: %s; "
                    "refusing to report success while evidence is inconsistent", exc,
                )
                return 1
            if marked:
                logger.info("marked prior publish manifest as state_committed=true")
            logger.info(
                "reconciled sync state from database (run %s, sources %s)",
                reconciled.get("run_id"), reconciled.get("sources"),
            )
    # quality report is staged here and only promoted to reports_dir after a
    # successful publish, so data/reports/ never describes a rejected candidate
    # (P2-01).
    staging_reports = reports_dir / ".staging"
    prev_sources = state.get("sync_data").get("sources", [])
    dropped = [s for s in prev_sources if s not in sources]
    added = [s for s in sources if s not in prev_sources]
    if existing > 0 and (added or dropped):
        # source-set change detection (P1-1): added AND removed sources are
        # both identified. Adding is safe (additive); dropping is refused
        # unless the user explicitly builds a partial candidate.
        if added:
            logger.info("source set change: adding %s (previous run used %s)", added, prev_sources)
        if dropped and not args.partial_ok:
            logger.error(
                "Database has %d digimon and was last synced with sources %s; "
                "this run drops %s, which would wipe their derived data. "
                "Re-run including them, or pass --partial-ok to build a partial "
                "candidate (still not published without --publish-partial).",
                existing, prev_sources, dropped,
            )
            return 1
        if dropped:
            logger.warning("source set change: dropping %s — building a partial candidate", dropped)

    # --force clears the repo-internal HTTP cache INSIDE the sync lock: doing it
    # before acquiring the lock could delete a cache another held sync is using
    # (the failing --force run would then destroy its cache before exiting).
    if args.force and not _clear_http_cache(cache_dir, db_path.parent):
        return 1

    cleanup_db_files(candidate)  # remove any stale candidate from a prior run
    conn: sqlite3.Connection | None = None
    fetcher: Fetcher | None = None
    keep_candidate = False
    keep_staging = False  # retain .staging when report promotion failed (P1-2)
    db_published = False  # becomes True once the live DB was atomically replaced
    try:
        conn = connect(candidate)
        create_schema(conn)
        if args.from_raw:
            records_by_source, failures, source_stats = _load_from_raw(sources)
        else:
            fetcher = make_fetcher(cache_dir=cache_dir, force=args.force)
            records_by_source, failures, source_stats = _fetch_sources(
                sources, fetcher, args.force, state, loader, persist_raw=persist_raw
            )

        if failures:
            # Hard failure: never publish. Build a best-effort inspection
            # candidate + report from whatever fetched, then exit non-zero.
            logger.error("required source(s) failed: %s", ", ".join(failures))
            if records_by_source:
                try:
                    _build_db(conn, records_by_source, sources, partial=True,
                              run_id=run_id, source_stats=source_stats,
                              failures=failures, started_at=started_at)
                    _write_validation_report(candidate, staging_reports, args.skip_validation)
                except Exception as exc:  # noqa: BLE001
                    logger.error("could not build inspection candidate: %r", exc)
            logger.error("sync FAILED; official database unchanged")
            return 1

        # Incremental no-op (T4.3): when every requested source is unchanged AND
        # the live DB already has data, there is nothing to rebuild — skip the
        # expensive merge and leave the DB untouched. Only reported when the
        # source fetch was complete and the full payload hash matches.
        partial = bool(existing > 0 and dropped)
        if existing > 0 and not partial and not args.force:
            all_unchanged = (
                set(sources).issubset(set(records_by_source))
                and not added
            )
            if all_unchanged:
                for name, records in records_by_source.items():
                    if state.get(name).get("content_hash") != _records_hash(records):
                        all_unchanged = False
                        break
            if all_unchanged:
                skip_noop = False
                if args.images:
                    prev_manifest = read_manifest(manifest_path_for(db_path)) or {}
                    if prev_manifest.get("image_stage") != "ok":
                        # --images must still run when the previous publish did
                        # not complete the image stage (skipped/failed/pending).
                        skip_noop = True
                        logger.info(
                            "incremental no-op skipped: --images requested and previous "
                            "image_stage=%s (not ok)", prev_manifest.get("image_stage"),
                        )
                if not skip_noop:
                    logger.info(
                        "all sources unchanged since the last successful sync; "
                        "incremental no-op (database already current)"
                    )
                    if not _backfill_manifest(db_path, state, reports_dir, sources):
                        logger.error(
                            "incremental no-op could not establish a consistent publish "
                            "manifest/report description; refusing to report success"
                        )
                        return 1
                    return 0

        snap_date = _build_db(conn, records_by_source, sources, partial=partial,
                              run_id=run_id, source_stats=source_stats,
                              failures=failures, started_at=started_at)

        # P1-02: on a FIRST sync, never publish an empty database — if every
        # source came back empty the candidate would silently become a blank
        # encyclopedia. Refuse (live DB unchanged) instead.
        if existing == 0:
            candidate_count = conn.execute("SELECT COUNT(*) FROM digimon").fetchone()[0]
            if candidate_count == 0:
                logger.error(
                    "candidate has 0 digimon on a first sync; refusing to publish "
                    "an empty database (live DB unchanged)"
                )
                cleanup_db_files(candidate)
                return 1

        # candidate validation is a publication gate (T1.4 / T2.10 / P0-2).
        # --skip-validation is a diagnosis/dev flag only: it must never let an
        # unvalidated candidate pass the publish gate, so the candidate is kept
        # for inspection but the live DB is left untouched and we exit non-zero.
        if args.skip_validation:
            checkpoint_ok = checkpoint_and_close(conn)
            conn = None
            keep_candidate = True
            if not checkpoint_ok:
                logger.error(
                    "WAL checkpoint failed during --skip-validation; candidate NOT "
                    "published and WAL retained for inspection (live DB unchanged)"
                )
                return 1
            cleanup_sidecars(candidate)
            logger.error(
                "validation skipped (--skip-validation): candidate built at %s "
                "for inspection but NOT published — an unvalidated database must "
                "not be marked publishable. Live DB unchanged.",
                candidate,
            )
            return 1

        try:
            report = _write_validation_report(candidate, staging_reports, skip=False)
        except ReportPublishError as exc:
            keep_staging = True
            logger.error(
                "validation report evidence failed: %s; candidate NOT published "
                "(live DB unchanged)", exc,
            )
            return 1
        if report["issue_counts"]["error"]:
            logger.error(
                "validation: %d errors; candidate NOT published (live DB unchanged)",
                report["issue_counts"]["error"],
            )
            return 1

        # preserve resolved/wontfix review history into the candidate first
        _preserve_review_history(db_path, conn)
        # preserve previous runs' source_sync/sync_run history (P1-1)
        _preserve_sync_history(db_path, conn)

        # Partial (source-subset) run: build + report but do NOT publish by
        # default. Publishing a partial snapshot requires an explicit override.
        if partial and not args.publish_partial:
            checkpoint_ok = checkpoint_and_close(conn)
            conn = None
            keep_candidate = True
            if not checkpoint_ok:
                logger.error(
                    "WAL checkpoint failed for partial candidate; NOT published and "
                    "WAL retained for inspection (live DB unchanged)"
                )
                return 1
            cleanup_sidecars(candidate)
            logger.info(
                "partial candidate built at %s; NOT published. "
                "Re-run with --publish-partial to publish a partial snapshot.",
                candidate,
            )
            return 0

        # Publish: checkpoint WAL into the main file, close all connections,
        # then atomically replace the live DB. A failed checkpoint means the
        # candidate file may silently lack WAL content — never publish it (P1-1).
        if not checkpoint_and_close(conn):
            logger.error(
                "WAL checkpoint failed; candidate NOT published (live DB unchanged)"
            )
            conn = None
            return 1
        conn = None

        # Candidate guard: self-contained (no sidecars), physically valid,
        # current schema, FK-clean and with business rows before replacing the
        # live DB. verify_integrity is kept as the first explicit gate.
        cleanup_sidecars(candidate)  # only the candidate's own empty sidecars
        if not verify_integrity(candidate) or not verify_publishable_database(candidate):
            logger.error(
                "candidate failed publishable/integrity verification; NOT published "
                "(live DB unchanged)"
            )
            cleanup_db_files(candidate)
            return 1

        expected_sha, actual_sha = _publish(candidate, db_path)
        db_published = True
        if not actual_sha or actual_sha != expected_sha:
            logger.error(
                "DATABASE PUBLISHED but final same-object verification failed "
                "(expected sha=%s, actual sha=%s); refusing to mark the snapshot complete",
                expected_sha, actual_sha,
            )
            return 1
        db_sha = actual_sha
        # promote the staged quality report right after the DB replace — before
        # the manifest is written — so data/reports/ describes the live DB and
        # the manifest's report_sha256 matches the final promoted file (P2-01).
        # The report's db_sha256 is re-stamped with the post-publish DB sha.
        try:
            report_promoted = _publish_reports(staging_reports, reports_dir, db_sha)
        except ReportPublishError as exc:
            keep_staging = True
            logger.error(
                "DATABASE PUBLISHED but the quality report could not be promoted: %s. "
                "Staged report retained at %s; re-run sync_data.py (it reconciles "
                "state from the database) or restore from a backup.",
                exc, staging_reports,
            )
            # Leave a durable draft manifest so the next run recognizes the
            # split and reconciles it instead of trusting the stale previous
            # manifest/state (report_sha256 is unknown -> null; recovery
            # regenerates the report from the published DB).
            draft = build_manifest(
                run_id=run_id,
                snapshot_date=snap_date,
                sources=sources,
                db_sha256=db_sha,
                report_sha256=None,
                schema_version=SCHEMA_VERSION,
                image_stage="pending" if args.images else "skipped",
                is_incremental_baseline=False,
                state_committed=False,
                notes="partial" if partial else None,
            )
            try:
                write_manifest(draft, manifest_path_for(db_path))
                logger.error(
                    "wrote draft publish manifest (state_committed=false, "
                    "report_sha256=null); the next sync_data.py run reconciles it"
                )
            except OSError as manifest_exc:
                logger.error(
                    "could not write draft publish manifest (%s); manual recovery required",
                    manifest_exc,
                )
            return 1
        if not report_promoted:
            # JSON promoted but the Markdown report failed — the JSON is the
            # authoritative report, so complete the sync; retain the staged MD for
            # the next real rebuild (P1-2).
            keep_staging = True
        report_path = reports_dir / "data-quality.json"
        report_sha = _sha256(report_path) if report_path.exists() else None
        manifest_path = manifest_path_for(db_path)

        # Durable publish manifest (S0-1): written BEFORE the state file is
        # updated with state_committed=false, then rewritten to true only after
        # .sync_state.json is durably saved. If the process dies between publish
        # and state save (or state.save() fails), the next run recognizes the
        # split via state_committed=false and reconciles state from the DB.
        manifest = build_manifest(
            run_id=run_id,
            snapshot_date=snap_date,
            sources=sources,
            db_sha256=db_sha,
            report_sha256=report_sha,
            schema_version=SCHEMA_VERSION,
            image_stage="pending" if args.images else "skipped",
            is_incremental_baseline=False,
            state_committed=False,
            notes="partial" if partial else None,
        )
        try:
            write_manifest(manifest, manifest_path)
        except OSError as exc:
            logger.error(
                "database published but publish manifest could not be written (%s); "
                "next sync will reconcile state from the database", exc,
            )
            return 1

        # state.save() failing after a successful publish is the "database
        # published but state not committed" split — it must not be a silent
        # success, and it must leave a recognizable recovery path (S0-1).
        _update_state(state, records_by_source, sources,
                      run_id=run_id, snapshot_date=snap_date)
        try:
            state.save()
        except OSError as exc:
            logger.error(
                "DATABASE PUBLISHED but sync state could not be committed: %s", exc
            )
            logger.error(
                "publish manifest at %s records state_committed=false; recovery: "
                "re-run sync_data.py (it reconciles state from the database), or "
                "confirm the DB is the one you want and delete %s",
                manifest_path, state.path,
            )
            return 1
        manifest["state_committed"] = True
        manifest["is_incremental_baseline"] = not partial
        try:
            write_manifest(manifest, manifest_path)
        except OSError as exc:
            # DB + state are committed; only the manifest finalization failed.
            # Never report success with a draft manifest left on disk: the next
            # run reconciles it from the database (P-1a).
            logger.error(
                "DATABASE PUBLISHED and sync state saved, but the publish "
                "manifest could not be finalized (on disk it remains "
                "state_committed=false): %s. Re-run sync_data.py to reconcile "
                "the manifest from the database.", exc,
            )
            return 1
        logger.info("snapshot published to %s", db_path)
        # (the staged quality report was already promoted right after publish)

        # optional images (only after a successful publish). The DB is already
        # published (valid canonical data); an image-stage failure is reported
        # and the run exits non-zero so the incomplete image cache is never
        # mistaken for a fully-clean sync (P1-1). The manifest's image_stage
        # distinguishes canonical-DB success from image-cache failure (S0-1).
        if args.images:
            from scripts.download_images import backfill_metadata, download_all, ensure_thumbnails

            image_stage_error: Exception | None = None
            done = refused = failed = 0
            derived = thumb_failed = 0
            try:
                done, refused, failed = download_all(db_path)
                conn = connect(db_path)
                try:
                    backfill_metadata(conn)
                    derived, thumb_failed = ensure_thumbnails(conn, force=args.force)
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001
                image_stage_error = exc
                logger.error("image stage raised an exception: %s", exc)
            logger.info("image stage: %d images, %d thumbnails derived, %d refused by policy",
                        done, derived, refused)
            if failed or thumb_failed or image_stage_error is not None:
                try:
                    run_conn = connect(db_path)
                    try:
                        run_conn.execute(
                            "UPDATE sync_run SET note = COALESCE(note,'') || '; image stage failed' "
                            "WHERE run_id = ?", [run_id],
                        )
                        run_conn.commit()
                    finally:
                        run_conn.close()
                except sqlite3.Error:
                    pass
            checkpoint_ok = False
            try:
                chk = connect(db_path)
                checkpoint_ok = checkpoint_and_close(chk)
            except sqlite3.Error as exc:
                logger.error("image stage: could not open DB for checkpoint: %s", exc)
            if not checkpoint_ok:
                logger.error(
                    "image stage: WAL checkpoint failed; db_sha256 may describe the "
                    "uncheckpointed file — DATABASE PUBLISHED but hash records stale"
                )
            db_sha = _sha256(db_path) if checkpoint_ok else None
            restamp_ok = False
            if db_sha:
                try:
                    _restamp_report_db_sha(report_path, db_sha)
                    report_data = json.loads(report_path.read_text("utf-8"))
                    restamp_ok = (
                        isinstance(report_data, dict)
                        and report_data.get("db_sha256") == db_sha
                    )
                    if not restamp_ok:
                        logger.error(
                            "image stage: re-stamped report does not bind database sha"
                        )
                except (OSError, ValueError) as exc:
                    logger.error(
                        "could not re-stamp report db_sha256 after image stage: %s — "
                        "DATABASE PUBLISHED but the report hash was NOT refreshed", exc,
                    )
            else:
                logger.error("image stage: report hash refresh skipped (no db_sha)")
            if restamp_ok and db_sha:
                manifest["database_sha256"] = db_sha
                new_report_sha = _sha256(report_path)
                if new_report_sha:
                    manifest["report_sha256"] = new_report_sha
                else:
                    manifest["report_sha256"] = None
                    restamp_ok = False
            else:
                # invalidate stale hashes instead of leaving pre-image-stage values
                manifest["database_sha256"] = None
                manifest["report_sha256"] = None
            stage_failed = bool(
                failed or thumb_failed or image_stage_error is not None
                or not checkpoint_ok or not restamp_ok
            )
            manifest["image_stage"] = "failed" if stage_failed else "ok"
            try:
                write_manifest(manifest, manifest_path)
                manifest_ok = True
            except OSError as exc:
                manifest_ok = False
                logger.error(
                    "could not record image stage in manifest: %s — DATABASE PUBLISHED "
                    "but the manifest was not updated", exc,
                )
            if stage_failed or not manifest_ok:
                logger.error(
                    "image stage incomplete: downloads_failed=%d thumbnails_failed=%d "
                    "exception=%r checkpoint=%s restamp=%s manifest=%s — the canonical DB "
                    "is published but image/hash records are incomplete; re-run "
                    "scripts/download_images.py or sync_data.py to reconcile",
                    failed, thumb_failed, image_stage_error, checkpoint_ok, restamp_ok,
                    manifest_ok,
                )
                return 1
        return 0
    except KeyboardInterrupt:
        if db_published:
            keep_staging = True
            logger.error(
                "interrupted AFTER the database was published; the DB at %s is the "
                "new snapshot but reports/manifest/state may be incomplete — "
                "re-run sync_data.py to reconcile", db_path,
            )
        else:
            logger.error("interrupted; official database unchanged")
        return 130
    except Exception as exc:  # noqa: BLE001
        if db_published:
            keep_staging = True
            logger.error(
                "sync FAILED after the database was published (%r); the DB at %s "
                "is the new snapshot but reports/manifest/state may be incomplete "
                "— re-run sync_data.py to reconcile", exc, db_path,
            )
        else:
            logger.error("sync FAILED; official database unchanged: %r", exc)
        return 1
    finally:
        if fetcher is not None:
            try:
                fetcher.close()
            except Exception as exc:  # noqa: BLE001
                logger.error("could not close HTTP fetcher cleanly: %s", exc)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.error("could not close candidate database cleanly: %s", exc)
        if not keep_candidate:
            try:
                cleanup_db_files(candidate)
            except Exception as exc:  # noqa: BLE001
                logger.error("could not clean candidate database files: %s", exc)
        # staged reports are either promoted (publish success), intentionally
        # discarded (pre-publish failure), or retained for recovery when a
        # post-publish report promotion failed (P1-2).
        if not keep_staging:
            try:
                shutil.rmtree(staging_reports, ignore_errors=True)
            except Exception as exc:  # noqa: BLE001
                logger.error("could not clean staging reports: %s", exc)


# console-script alias: `sync-data` (see pyproject.toml [project.scripts])
main = run

if __name__ == "__main__":
    raise SystemExit(run())
