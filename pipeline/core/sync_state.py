"""Sync state tracking for incremental updates (product spec §47)."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import SYNC_STATE_PATH
from .manifest import manifest_path_for, read_manifest

_SAVE_LOCKS: dict[str, threading.RLock] = {}
_SAVE_LOCKS_GUARD = threading.Lock()


def _is_plain_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve()).casefold()
    with _SAVE_LOCKS_GUARD:
        lock = _SAVE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SAVE_LOCKS[key] = lock
        return lock


@contextmanager
def _state_file_lock(path: Path) -> Iterator[None]:
    """Cross-thread + cross-process lock for state save/replace.

    Uses an OS advisory lock in the system temp dir keyed by the state path, so
    no extra lock file is left in the user's data directory. Retries briefly
    when another process holds it; a unique temp file + os.replace is always
    used regardless, so readers never observe a partial JSON document.
    """
    from .lock import SyncLock, SyncLockError

    tlock = _thread_lock_for(path)
    with tlock:
        key = hashlib.sha256(str(path.resolve()).casefold().encode("utf-8")).hexdigest()[:16]
        lock_path = Path(tempfile.gettempdir()) / f"digidex-state-{key}.lock"
        deadline = time.monotonic() + 10.0
        while True:
            try:
                with SyncLock(lock_path):
                    yield
                return
            except SyncLockError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)


class SyncState:
    """Persists per-source state: last_seen_at, content_hash, records."""

    def __init__(self, path: Path = SYNC_STATE_PATH) -> None:
        self.path = path
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text("utf-8"))
                if not isinstance(data, dict):
                    self._data = {}
                    return
                # Validate each source entry independently: a malformed entry
                # (null/list/string, bad records count, bad hash type) is
                # isolated/dropped while valid sources are preserved.
                clean: dict[str, dict[str, Any]] = {}
                for key, value in data.items():
                    if not isinstance(key, str) or not isinstance(value, dict):
                        continue
                    entry = dict(value)
                    if "records" in entry and not _is_plain_nonneg_int(entry.get("records")):
                        continue
                    for field in ("content_hash", "payload_hash"):
                        if field in entry and entry[field] is not None \
                                and not isinstance(entry[field], str):
                            entry = {}
                            break
                    if not entry and value:
                        continue
                    clean[key] = entry
                self._data = clean
            else:
                self._data = {}
        except (OSError, ValueError):
            # A half-written state file (e.g. process killed mid-write) must not
            # crash the sync — fall back to empty state rather than raising.
            self._data = {}

    def get(self, source: str) -> dict[str, Any]:
        value = self._data.get(source)
        if not isinstance(value, dict):
            value = {}
            self._data[source] = value
        return value

    def set(self, source: str, **values: Any) -> None:
        entry = self.get(source)
        entry.update(values)

    def unchanged(self, source: str, content_hash: str) -> bool:
        """True when this source has already been ingested with this hash."""
        return self.get(source).get("content_hash") == content_hash

    def previous_records(self, source: str) -> int:
        """How many records the last *successful* sync reported for a source."""
        value = self.get(source).get("records", 0)
        return value if _is_plain_nonneg_int(value) else 0

    def save(self) -> None:
        """Persist state atomically with a unique temp file and save lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _state_file_lock(self.path):
            tmp = self.path.with_name(
                f".{self.path.name}.{os.getpid()}.{threading.get_ident()}."
                f"{os.urandom(4).hex()}.tmp"
            )
            try:
                tmp.write_text(
                    json.dumps(self._data, indent=2, ensure_ascii=False), "utf-8"
                )
                os.replace(tmp, self.path)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    def reconcile_from_db(self, db_path: str | Path, *, allow_draft: bool = False) -> bool:
        """Rebuild per-source state from the database's latest successful run.

        Recovery path for the "database published but state not committed" split
        (S0-1): the live DB is the source of truth, so when `.sync_state.json`
        has no source set yet the DB has one, we reconstruct the incremental
        markers (per-source payload hash + record count + source set) from the
        DB's own `sync_run` / `source_sync` rows instead of trusting a stale or
        missing state file.

        Returns True when the state was rebuilt; False when the DB has no
        successful run to reconcile from (caller should leave state as-is).
        """
        import sqlite3

        from .schema import readonly_uri

        try:
            conn = sqlite3.connect(readonly_uri(db_path), uri=True)
            conn.row_factory = sqlite3.Row
            try:
                run = conn.execute(
                    """SELECT run_id, sources, status, snapshot_date FROM sync_run
                       ORDER BY (started_at IS NULL), started_at DESC, run_id DESC
                       LIMIT 1"""
                ).fetchone()
                if run is None or run["status"] != "ok":
                    return False
                # A completed publish that is explicitly NOT an incremental
                # baseline (e.g. a partial source-subset publish) must never seed
                # incremental markers after state loss — that would let a later
                # sync take the no-op path against a knowingly-incomplete
                # snapshot (P2). state_committed=True is required so the
                # unfinished "published but state not committed" draft manifest
                # (state_committed=False) is still reconcilable — that split is
                # exactly what this recovery exists for (S0-1).
                if not self._manifest_allows_reconcile(
                    db_path, run["run_id"], allow_draft=allow_draft
                ):
                    return False
                rows = conn.execute(
                    """SELECT source, content_hash, payload_hash, records,
                              last_seen_at
                       FROM source_sync WHERE run_id = ?""",
                    [run["run_id"]],
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return False

        self._data = {}
        self.set(
            "sync_data",
            sources=[s for s in (run["sources"] or "").split(",") if s],
            run_id=run["run_id"],
            snapshot_date=run["snapshot_date"],
        )
        for r in rows:
            digest = r["content_hash"] or r["payload_hash"] or None
            self.set(
                r["source"],
                content_hash=digest,
                payload_hash=r["payload_hash"] or digest,
                last_seen_at=r["last_seen_at"],
                records=r["records"],
            )
        return True

    def _manifest_allows_reconcile(self, db_path: str | Path, run_id: str,
                                   *, allow_draft: bool = False) -> bool:
        """Decide whether the publish manifest allows seeding incremental state.

        Accepted by default: a completed baseline manifest for this exact run
        (state_committed=True, is_incremental_baseline=True) or no manifest
        (legacy). Rejected: completed non-baseline (partial), or any draft
        (state_committed=False) unless the caller is the explicit recovery
        path (allow_draft=True), which itself validates partial/draft evidence.
        """
        manifest = read_manifest(manifest_path_for(db_path))
        if not isinstance(manifest, dict) or manifest.get("run_id") != run_id:
            return True
        committed = manifest.get("state_committed")
        baseline = manifest.get("is_incremental_baseline")
        if committed is True and baseline is True:
            return True
        if committed is True and baseline is False:
            return False
        if committed is False:
            # An uncommitted draft is only reconcilable through the dedicated
            # recovery path (which rejects partial/notes and validates hashes).
            return bool(allow_draft and manifest.get("notes") != "partial")
        # Unknown/missing boolean fields: fail closed.
        return False
