"""Helium P1 utility-script contracts (synthetic temp DBs only)."""
from __future__ import annotations

import hashlib
import json

from pipeline.core.schema import connect, create_schema


def test_generate_transliterations_apply_refreshes_report_and_manifest(tmp_path, monkeypatch):
    import scripts.generate_transliterations as gt
    from pipeline.core.manifest import (
        build_manifest,
        manifest_path_for,
        read_manifest,
        write_manifest,
    )

    db = tmp_path / "digidex.sqlite"
    conn = connect(db)
    create_schema(conn)
    conn.execute(
        "INSERT INTO digimon(id, canonical_slug, name_en, name_ja, name_zh_cn) "
        "VALUES(1,'piyomon','Piyomon','ピヨモン',NULL)"
    )
    conn.commit()
    conn.close()
    db_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    mpath = manifest_path_for(db)
    write_manifest(
        build_manifest(
            run_id="r1", snapshot_date="2026-12-24", sources=["dapi"],
            db_sha256=db_sha, report_sha256=None, schema_version=9,
            image_stage="skipped", is_incremental_baseline=True, state_committed=True,
        ),
        mpath,
    )
    out = tmp_path / "candidates.md"
    rc = gt.main(["--db", str(db), "--apply", "--out", str(out)])
    assert rc == 0
    assert out.exists()
    conn = connect(db)
    row = conn.execute(
        "SELECT name_zh_cn, name_zh_cn_status, name_zh_cn_verified FROM digimon WHERE id=1"
    ).fetchone()
    conn.close()
    assert row["name_zh_cn"] and row["name_zh_cn_status"] == "transliteration"
    assert row["name_zh_cn_verified"] == 0
    m = read_manifest(mpath)
    new_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    assert m["database_sha256"] == new_sha
    report = tmp_path / "reports" / "data-quality.json"
    assert report.exists()
    assert m["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
    assert json.loads(report.read_text("utf-8"))["db_sha256"] == new_sha


def test_generate_transliterations_missing_db_is_clean(tmp_path):
    import scripts.generate_transliterations as gt

    missing = tmp_path / "absent.sqlite"
    assert gt.main(["--db", str(missing), "--out", str(tmp_path / "c.md")]) == 2
    assert not missing.exists()
