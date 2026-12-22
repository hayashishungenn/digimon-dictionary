"""digidb adapter fetch contract (next-stage P1).

Regression coverage for the conditional crash where ``DigiDbAdapter.fetch``
called ``self._report(...)`` without inheriting ``SourceAdapter`` — it only
fired when a local dataset existed, so the empty-dataset path hid it.
"""
from __future__ import annotations

import json

import pipeline.sources.digidb as digidb
from pipeline.sources.base import SourceAdapter
from pipeline.sources.digidb import DigiDbAdapter


def test_digidb_fetch_with_dataset_reports_and_parses(tmp_path, monkeypatch):
    dataset = tmp_path / "digidb.json"
    dataset.write_text(json.dumps([
        {"no": 1, "digimon": "Agumon", "hp": "100", "sp": "20", "atk": "10",
         "def": "8", "int": "5", "spd": "12", "memory": "3",
         "equip slots": "1", "stage": "Rookie", "attribute": "Fire"},
        {"no": 2, "digimon": "Gabumon", "hp": "90", "sp": "25", "atk": "9",
         "def": "9", "int": "7", "spd": "11", "memory": "3",
         "equip slots": "1", "stage": "Rookie", "attribute": "Water"},
        {"no": 3},  # no name -> skipped, not fabricated
    ]), encoding="utf-8")
    monkeypatch.setattr(digidb, "DIGIDB_JSON", dataset)

    adapter = DigiDbAdapter()
    assert isinstance(adapter, SourceAdapter)
    records = adapter.fetch()
    assert [r.source_id for r in records] == ["1", "2"]
    assert adapter.fetch_report == {
        "parsed_count": 2, "expected_count": 2, "raw_completeness": True,
    }
    assert records[0].extra["game_stats"]["hp"] == 100
    assert records[0].extra["game_stats"]["element"] == "Fire"


def test_digidb_fetch_without_dataset_is_empty_not_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(digidb, "DIGIDB_JSON", tmp_path / "absent.json")
    adapter = DigiDbAdapter()
    assert adapter.fetch() == []
    assert adapter.fetch_report == {
        "parsed_count": 0, "expected_count": 0, "raw_completeness": True,
    }
