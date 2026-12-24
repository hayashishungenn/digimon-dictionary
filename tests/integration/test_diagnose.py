"""S1-4 tests: the diagnose script is read-only, structured, and never leaks
environment secrets."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess

import pytest

import scripts.diagnose as diagnose


def test_diagnose_json_reports_facts(tmp_path, capsys):
    """A fixture DB yields structured versions/database/sync facts, exit 0."""
    from tests.conftest import build_fixture_db

    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.execute(
        """INSERT INTO sync_run(run_id, status, sources, snapshot_date, started_at, finished_at)
           VALUES('run-x','ok','dapi','2026-08-15','2026-08-15T00:00:00+00:00','2026-08-15T00:00:01+00:00')"""
    )
    conn.commit()
    conn.close()

    rc = diagnose.main(["--json", "--db", str(db)])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["versions"]["python"].startswith("Python")
    assert report["database"]["path"] == str(db)
    assert report["database"]["exists"] is True
    assert report["database"]["integrity_ok"] is True
    assert report["database"]["snapshot_date"]  # date is runtime, not hardcoded
    assert report["database"]["counts"]["total"] == 6
    assert report["last_sync"]["run_id"] == "run-x"
    assert report["last_sync"]["status"] == "ok"


def test_diagnose_image_path_contract(tmp_path, capsys):
    """P0-0/P0-1: diagnose counts absolute vs relative local_path, thumbnail
    rows in the DB, and populated digimon.thumbnail — proving whether the image
    path contract (relative-or-NULL) holds."""
    from tests.conftest import build_fixture_db

    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    did = conn.execute("SELECT id FROM digimon WHERE canonical_slug='agumon'").fetchone()[0]
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path, download_status)
           VALUES(?, 'main_image', 'https://x/1.png', ?, 'downloaded')""",
        [did, r"C:\Users\old\Github\Digimon_Dictionary\data\images\digi_00001_Agumon.png"],
    )
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path, download_status)
           VALUES(?, 'main_image', 'https://x/2.png', ?, 'downloaded')""",
        [did, "digi_00002_f1e2a3.png"],
    )
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, local_path, download_status)
           VALUES(?, 'thumbnail', ?, 'downloaded')""",
        [did, "thumbs/digi_00001.png"],
    )
    conn.execute("UPDATE digimon SET thumbnail=? WHERE id=?", ["thumbs/digi_00001.png", did])
    conn.commit()
    conn.close()

    rc = diagnose.main(["--json", "--db", str(db)])
    assert rc == 0
    contract = json.loads(capsys.readouterr().out)["database"]["image_path_contract"]
    assert contract["absolute_local_paths"] == 1
    assert contract["relative_local_paths"] == 2
    assert contract["thumbnails_in_db"] == 1
    assert contract["digimon_with_thumbnail"] == 1


def test_diagnose_manifest_consistency(tmp_path, capsys):
    """P0-2: diagnose reports manifest/db/report hash consistency, and flags a
    stale manifest after the DB bytes change."""
    from pipeline.core.manifest import (
        build_manifest,
        manifest_path_for,
        write_manifest,
    )
    from tests.conftest import build_fixture_db

    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.close()
    report = tmp_path / "reports" / "data-quality.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    manifest = build_manifest(
        run_id="r9", snapshot_date="2026-08-15", sources=["dapi"],
        db_sha256="0" * 64, report_sha256="0" * 64, schema_version=8,
        image_stage="ok", is_incremental_baseline=True, state_committed=True,
    )
    write_manifest(manifest, manifest_path_for(db))
    report.write_text(json.dumps({"db_sha256": "0" * 64}), "utf-8")

    rc = diagnose.main(["--json", "--db", str(db)])
    assert rc == 0
    cons = json.loads(capsys.readouterr().out)["manifest_consistency"]
    assert cons["manifest_present"] is True
    # the fake hashes don't match the real db/report -> every check is False
    assert cons["database_sha256_matches_db"] is False
    assert cons["report_sha256_matches_report"] is False
    assert cons["report_db_sha256_matches_db"] is False
    # manifest schema_version=8 vs the fixture DB's user_version=9
    assert cons["schema_version_matches_db"] is False
    assert cons["image_stage"] == "ok"


def test_diagnose_missing_db_is_graceful(tmp_path, capsys):
    rc = diagnose.main(["--json", "--db", str(tmp_path / "absent.sqlite")])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["database"]["exists"] is False
    assert report["database"]["integrity_ok"] is None


def test_diagnose_never_leaks_environment(tmp_path, capsys):
    """The report must not contain any environment variable values or secrets."""
    from tests.conftest import build_fixture_db

    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.close()

    # plant a "secret" in the environment and confirm it never appears
    os.environ["DIGIDEX_SUPER_SECRET_TOKEN"] = "super-secret-value-xyz"
    os.environ["PATH"] = os.environ.get("PATH", "")  # exists on all platforms
    try:
        diagnose.main(["--json", "--db", str(db)])
        out = capsys.readouterr().out
    finally:
        os.environ.pop("DIGIDEX_SUPER_SECRET_TOKEN", None)

    assert "super-secret-value-xyz" not in out
    # env var NAMES aren't printed either (no DIGIDEX_ env values leak)
    assert "DIGIDEX_SUPER_SECRET_TOKEN" not in out
    # PATH's value is not echoed
    for part in os.environ["PATH"].split(os.pathsep):
        if part and len(part) > 3:
            assert part not in out, f"PATH segment leaked: {part}"


def test_diagnose_resolves_npm_when_installed():
    """P3: on Windows npm is a .cmd shim — _run must resolve the executable via
    shutil.which's full path and never report '(not found)' when npm exists."""
    if shutil.which("npm") is None and shutil.which("npm.cmd") is None:
        pytest.skip("npm not installed on this machine")
    version = diagnose._run(["npm", "--version"])
    assert version != "(not found)"
    assert version and version[0].isdigit()


# ---------------------------------------------------------------------------
# P-1b: target-db report path + self_check diagnose gate
# ---------------------------------------------------------------------------
def test_diagnose_quality_report_uses_target_db_reports_dir(tmp_path, capsys):
    from tests.conftest import build_fixture_db

    target_dir = tmp_path / "target"
    target_dir.mkdir()
    db = target_dir / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.close()
    db_sha = hashlib.sha256(db.read_bytes()).hexdigest()

    target_report = target_dir / "reports" / "data-quality.json"
    other_report = tmp_path / "other" / "reports" / "data-quality.json"
    target_report.parent.mkdir(parents=True)
    other_report.parent.mkdir(parents=True)

    # another directory's report matches the target DB; target's own is wrong
    other_report.write_text(json.dumps({"db_sha256": db_sha}), "utf-8")
    target_report.write_text(json.dumps({"db_sha256": "0" * 64}), "utf-8")
    assert diagnose.main(["--json", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["quality_report_matches_db"] is False

    # correct target report; the other directory is wrong and must be ignored
    target_report.write_text(json.dumps({"db_sha256": db_sha}), "utf-8")
    other_report.write_text(json.dumps({"db_sha256": "f" * 64}), "utf-8")
    assert diagnose.main(["--json", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["quality_report_matches_db"] is True

    # missing target report -> None even though the other directory matches
    other_report.write_text(json.dumps({"db_sha256": db_sha}), "utf-8")
    target_report.unlink()
    assert diagnose.main(["--json", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["quality_report_matches_db"] is None


def _diagnose_report() -> dict:
    return {
        "quality_report_matches_db": True,
        "database": {"exists": True, "integrity_ok": True},
        "manifest_consistency": {
            "manifest_present": True,
            "database_sha256_matches_db": True,
            "report_sha256_matches_report": True,
            "report_db_sha256_matches_db": True,
            "schema_version_matches_db": True,
            "run_id": "run-x",
            "image_stage": "skipped",
            "state_committed": True,
        },
    }


def _run_diagnose_step_with_json(tmp_path, monkeypatch, payload=None, *, returncode=0,
                                 stdout=None):
    import scripts.self_check as self_check

    text = json.dumps(payload) if stdout is None else stdout

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0] if args else kwargs.get("args") or [], returncode,
            stdout=text, stderr="",
        )

    monkeypatch.setattr(self_check.subprocess, "run", fake_run)
    return self_check.run_diagnose_step("diagnose", ["diagnose", "--json"], tmp_path)


def test_self_check_accepts_ok_and_skipped_image_stage(tmp_path, monkeypatch, capsys):
    report = _diagnose_report()
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    out = capsys.readouterr().out
    assert ok is True
    assert "image_stage=skipped" in out
    assert "not executed" in out

    report["manifest_consistency"]["image_stage"] = "ok"
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    out = capsys.readouterr().out
    assert ok is True
    assert "image_stage=ok" in out


@pytest.mark.parametrize("bad_value", [False, None, "true", 1, 0])
@pytest.mark.parametrize("key", [
    "quality_report_matches_db",
    "manifest_present",
    "state_committed",
    "database_sha256_matches_db",
    "report_sha256_matches_report",
    "report_db_sha256_matches_db",
    "schema_version_matches_db",
    "database_exists",
    "integrity_ok",
])
def test_self_check_rejects_non_true_required_fields(tmp_path, monkeypatch, capsys, key, bad_value):
    report = _diagnose_report()
    if key == "quality_report_matches_db":
        report[key] = bad_value
    elif key in ("database_exists", "integrity_ok"):
        report["database"]["exists" if key == "database_exists" else "integrity_ok"] = bad_value
    else:
        report["manifest_consistency"][key] = bad_value
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    out = capsys.readouterr().out
    assert ok is False
    assert "FAIL:" in out
    assert key in out


@pytest.mark.parametrize("key", [
    "quality_report_matches_db",
    "manifest_present",
    "state_committed",
    "database_sha256_matches_db",
    "report_sha256_matches_report",
    "report_db_sha256_matches_db",
    "schema_version_matches_db",
    "database_exists",
    "integrity_ok",
])
def test_self_check_rejects_missing_required_fields(tmp_path, monkeypatch, capsys, key):
    report = _diagnose_report()
    if key == "quality_report_matches_db":
        report.pop(key)
    elif key in ("database_exists", "integrity_ok"):
        report["database"].pop("exists" if key == "database_exists" else "integrity_ok")
    else:
        report["manifest_consistency"].pop(key)
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    out = capsys.readouterr().out
    assert ok is False
    assert "FAIL:" in out
    assert key in out


@pytest.mark.parametrize("image_stage", ["failed", "pending", "unknown", "", None])
def test_self_check_rejects_unfinished_or_unknown_image_stage(tmp_path, monkeypatch, capsys,
                                                              image_stage):
    report = _diagnose_report()
    report["manifest_consistency"]["image_stage"] = image_stage
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    out = capsys.readouterr().out
    assert ok is False
    assert "FAIL:" in out
    assert "image_stage" in out


def test_self_check_rejects_missing_image_stage(tmp_path, monkeypatch, capsys):
    report = _diagnose_report()
    report["manifest_consistency"].pop("image_stage")
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    out = capsys.readouterr().out
    assert ok is False
    assert "image_stage" in out


def test_self_check_handles_invalid_json_and_process_failure(tmp_path, monkeypatch, capsys):
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, {}, returncode=1)
    assert ok is False
    capsys.readouterr()
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, {}, stdout="{not json")
    assert ok is False
    capsys.readouterr()
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, {}, stdout="[]")
    assert ok is False
    capsys.readouterr()
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, {"manifest_consistency": {}})
    assert ok is False
    capsys.readouterr()


def test_self_check_rejects_uncommitted_manifest_from_real_diagnose(tmp_path, monkeypatch, capsys):
    """P-1b: feed the real diagnose JSON of a draft-manifest fixture (all four
    hash checks true, state_committed=false) into the actual diagnose step."""
    from pipeline.core.manifest import build_manifest, manifest_path_for, write_manifest
    from tests.conftest import build_fixture_db

    db = tmp_path / "digidex.sqlite"
    conn = build_fixture_db(db)
    conn.close()
    reports = tmp_path / "reports"
    reports.mkdir()
    db_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    report_path = reports / "data-quality.json"
    report_path.write_text(json.dumps({"db_sha256": db_sha, "issues": []}), "utf-8")
    report_sha = hashlib.sha256(report_path.read_bytes()).hexdigest()
    manifest = build_manifest(
        run_id="run-draft", snapshot_date="2026-08-15", sources=["dapi"],
        db_sha256=db_sha, report_sha256=report_sha, schema_version=9,
        image_stage="skipped", is_incremental_baseline=False, state_committed=False,
    )
    write_manifest(manifest, manifest_path_for(db))

    assert diagnose.main(["--json", "--db", str(db)]) == 0
    diag = json.loads(capsys.readouterr().out)
    assert diag["quality_report_matches_db"] is True
    consistency = diag["manifest_consistency"]
    assert consistency["manifest_present"] is True
    assert consistency["database_sha256_matches_db"] is True
    assert consistency["report_sha256_matches_report"] is True
    assert consistency["report_db_sha256_matches_db"] is True
    assert consistency["schema_version_matches_db"] is True
    assert consistency["state_committed"] is False

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0] if args else [], 0, stdout=json.dumps(diag), stderr="",
        )

    import scripts.self_check as self_check

    monkeypatch.setattr(self_check.subprocess, "run", fake_run)
    ok = self_check.run_diagnose_step("diagnose", ["diagnose", "--json"], tmp_path)
    out = capsys.readouterr().out
    assert ok is False
    assert "state_committed" in out


def test_self_check_rejects_missing_database_section(tmp_path, monkeypatch, capsys):
    report = _diagnose_report()
    report.pop("database")
    ok = _run_diagnose_step_with_json(tmp_path, monkeypatch, report)
    assert ok is False
    capsys.readouterr()
