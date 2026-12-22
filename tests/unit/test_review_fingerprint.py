"""Review-queue fingerprint dedup (next-stage P1).

The same problem re-queued on a rebuild must not duplicate, and a
resolved/wontfix decision must suppress regeneration of the same item.
"""
from __future__ import annotations

from pipeline.core.schema import connect, create_schema
from pipeline.merge.store import CanonicalStore


def _store(tmp_path, name="t.sqlite"):
    conn = connect(tmp_path / name)
    create_schema(conn)
    return conn, CanonicalStore(conn, run_id="run-1")


def test_queue_review_dedups_same_problem(tmp_path):
    conn, store = _store(tmp_path)
    store.queue_review("digimon", None, "ambiguous_name", {"a": 1, "b": 2})
    # same canonical detail (key order differs) -> same fingerprint -> no dup
    store.queue_review("digimon", None, "ambiguous_name", {"b": 2, "a": 1})
    store.commit()
    rows = conn.execute(
        "SELECT fingerprint FROM manual_review_queue"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["fingerprint"] and len(rows[0]["fingerprint"]) == 64
    conn.close()


def test_wontfix_suppresses_regeneration(tmp_path):
    conn, store = _store(tmp_path)
    store.queue_review("digimon", 7, "needs review", {"slug": "agumon"})
    store.commit()
    conn.execute(
        "UPDATE manual_review_queue SET status='wontfix', note='accepted gap' "
        "WHERE entity_id=7"
    )
    conn.commit()
    # a later rebuild re-queues the same problem: fingerprint collides with the
    # wontfix row, so it stays suppressed instead of resurrecting as open.
    store.queue_review("digimon", 7, "needs review", {"slug": "agumon"})
    store.commit()
    rows = conn.execute(
        "SELECT status, note FROM manual_review_queue WHERE entity_id=7"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "wontfix"
    assert rows[0]["note"] == "accepted gap"
    conn.close()


def test_resolved_does_not_resurrect_as_open(tmp_path):
    conn, store = _store(tmp_path)
    store.queue_review("edge", None, "unresolved target", {"slug": "x"})
    store.commit()
    conn.execute(
        "UPDATE manual_review_queue SET status='resolved' WHERE reason='unresolved target'"
    )
    conn.commit()
    store.queue_review("edge", None, "unresolved target", {"slug": "x"})
    store.commit()
    rows = conn.execute("SELECT status FROM manual_review_queue").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "resolved"
    conn.close()
