"""P3 backup/restore safety regressions (synthetic temp dirs only)."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from pipeline.core import backup as bk
from pipeline.core.backup import BackupError, create_backup, restore_backup


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _bare_db(path: Path) -> Path:
    c = sqlite3.connect(path)
    c.execute("PRAGMA user_version=0")
    c.execute("CREATE TABLE digimon(id INTEGER PRIMARY KEY, canonical_slug TEXT)")
    c.execute("INSERT INTO digimon(canonical_slug) VALUES('a')")
    c.commit()
    c.close()
    return path


def _valid_backup(tmp_path: Path, name: str = "b1") -> Path:
    db = _bare_db(tmp_path / f"src-{name}.sqlite")
    out = tmp_path / "backups" / name
    create_backup(db_path=db, out_dir=out, lock=False)
    return out


def test_p0_1_create_backup_never_deletes_or_overwrites_existing_user_dir(tmp_path):
    """P0-1: pre-existing out_dir (with unrelated user files/images) is rejected
    and left byte-for-byte unchanged even when DB validation would fail."""
    db = tmp_path / "invalid.sqlite"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE t(x)")
    c.commit()
    c.close()
    out = tmp_path / "existing_user_dir"
    out.mkdir()
    user_file = out / "user_important.txt"
    user_file.write_text("USER-DATA", encoding="utf-8")
    user_img_dir = out / "images"
    user_img_dir.mkdir()
    (user_img_dir / "keep.png").write_bytes(b"KEEP-IMAGE")
    before = {str(p.relative_to(out)): _sha(p) for p in out.rglob("*") if p.is_file()}

    with pytest.raises(BackupError):
        create_backup(db_path=db, out_dir=out, with_images=True, lock=False)

    assert out.is_dir()
    after = {str(p.relative_to(out)): _sha(p) for p in out.rglob("*") if p.is_file()}
    assert after == before
    assert user_file.read_text("utf-8") == "USER-DATA"
    # no staging residue left beside it
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(f".{out.name}.staging-")] == []


def test_p0_2_restore_interrupt_after_first_move_restores_or_preserves_original(tmp_path, caplog):
    """P0-2: KeyboardInterrupt after the first os.replace(target, original) must
    either roll back the original DB or retain a recoverable copy; never delete it."""
    backup = _valid_backup(tmp_path, "b1")
    target = tmp_path / "live.sqlite"
    original_bytes = b"ORIGINAL-LIVE-DB-BYTES"
    target.write_bytes(original_bytes)
    real_replace = os.replace
    moved = {"n": 0}

    def interrupt_after_original_move(src, dst):
        real_replace(src, dst)
        if Path(dst).name.startswith("orig-") and moved["n"] == 0:
            moved["n"] += 1
            raise KeyboardInterrupt("injected after first move")

    with mock.patch.object(bk.os, "replace", interrupt_after_original_move):
        with pytest.raises(KeyboardInterrupt):
            restore_backup(
                backup, db_path=target,
                state_path=tmp_path / ".sync_state.json",
                manifest_path=tmp_path / ".publish_manifest.json",
                reports_dir=tmp_path / "reports",
            )
    assert moved["n"] == 1
    if target.exists():
        assert target.read_bytes() == original_bytes
    else:
        # allowed fallback: recoverable original copy retained & reported
        copies = list(tmp_path.glob(".digidex-rollback-*/orig-*"))
        assert copies and any(p.read_bytes() == original_bytes for p in copies)
        assert "recover" in caplog.text.lower()


def test_prune_keep_exact_resolves_relative_and_absolute_paths(tmp_path, monkeypatch):
    """R-3: relative backup_root + resolved absolute keep_exact must not delete keep_exact."""
    old_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        root = Path("backups")
        for name in ("backup-a", "backup-b"):
            d = root / name
            d.mkdir(parents=True)
            (d / "backup.json").write_text("{}", encoding="utf-8")
        keep = root / "backup-a"
        removed = bk.prune_backups(root, keep=0, keep_exact=keep.resolve())
        assert keep.exists()
        assert keep.resolve() not in {p.resolve() for p in removed}
        assert not (root / "backup-b").exists()
        # keep=1 also retains keep_exact
        (root / "backup-c").mkdir()
        (root / "backup-c" / "backup.json").write_text("{}", encoding="utf-8")
        removed2 = bk.prune_backups(root, keep=1, keep_exact=keep.resolve())
        assert keep.exists()
        assert keep.resolve() not in {p.resolve() for p in removed2}
    finally:
        os.chdir(old_cwd)


def test_default_backup_names_do_not_collide_and_failed_second_keeps_first(tmp_path, monkeypatch):
    db = _bare_db(tmp_path / "src.sqlite")
    monkeypatch.setattr(bk, "_now_ts", lambda: "20261225T120000.000")
    first = create_backup(db_path=db, out_dir=None, lock=False)
    assert bk.validate_backup(first)["database_sha256"]
    # second default backup with the same frozen timestamp gets a unique name
    second = create_backup(db_path=db, out_dir=None, lock=False)
    assert second != first
    assert bk.validate_backup(first) and bk.validate_backup(second)
    # a failing backup must not corrupt the existing completed backups
    bad = tmp_path / "bad.sqlite"
    c = sqlite3.connect(bad)
    c.execute("CREATE TABLE t(x)")
    c.commit()
    c.close()
    with pytest.raises(BackupError):
        create_backup(db_path=bad, out_dir=None, lock=False)
    assert bk.validate_backup(first) and bk.validate_backup(second)
    assert not [p for p in first.parent.iterdir() if p.name.startswith(".") and "staging" in p.name]


def test_create_backup_rejects_symlink_in_image_source(tmp_path):
    db = _bare_db(tmp_path / "src.sqlite")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"PRIVATE")
    images = tmp_path / "images"
    images.mkdir()
    link = images / "leak.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation not permitted: {exc}")
    out = tmp_path / "backups" / "b-symlink"
    with pytest.raises(BackupError, match="symlink|link"):
        create_backup(db_path=db, out_dir=out, with_images=True, images_dir=images, lock=False)
    assert not out.exists()
    assert not list(tmp_path.glob(".b-symlink.staging-*"))


def test_create_backup_hash_read_failure_fails_closed(tmp_path, monkeypatch):
    db = _bare_db(tmp_path / "src.sqlite")
    state = tmp_path / "state.json"
    state.write_text('{"sync_data":{"sources":["dapi"]}}', encoding="utf-8")
    out = tmp_path / "backups" / "b-hash"
    real_read = Path.read_bytes

    def fail_state_read(self):
        if Path(self).name == ".sync_state.json":
            raise OSError("simulated read failure")
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", fail_state_read)
    with pytest.raises(BackupError, match="SHA-256|read"):
        create_backup(db_path=db, out_dir=out, state_path=state, lock=False)
    assert not out.exists()
    assert not list(tmp_path.glob(".b-hash.staging-*"))


def test_validate_backup_rejects_forged_or_missing_run_and_snapshot_evidence(tmp_path):
    # bare DB has no sync_run and no snapshot table rows
    backup = _valid_backup(tmp_path, "b-id")
    meta = json.loads((backup / "backup.json").read_text("utf-8"))
    for idx, mutation in enumerate((
        {"run_id": "forged-run"},
        {"sources": ["dapi"]},
        {"snapshot_date": "2026-01-01"},
        {"run_id": "forged-run", "sources": ["dapi"], "snapshot_date": "2026-01-01"},
    )):
        bad = tmp_path / "backups" / f"bad-{idx}"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(backup, bad)
        m = {**meta, **mutation}
        (bad / "backup.json").write_text(json.dumps(m), encoding="utf-8")
        with pytest.raises(BackupError):
            bk.validate_backup(bad)
    # DB with a real latest run requires a matching run_id (null/missing rejected)
    db = tmp_path / "with-run.sqlite"
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version=0")
    c.execute("CREATE TABLE digimon(id INTEGER PRIMARY KEY, canonical_slug TEXT)")
    c.execute("CREATE TABLE sync_run(run_id TEXT, started_at TEXT, status TEXT, sources TEXT, snapshot_date TEXT)")
    c.execute("INSERT INTO digimon(canonical_slug) VALUES('a')")
    c.execute("INSERT INTO sync_run VALUES('run-1','2026-01-01T00:00:00+00:00','ok','dapi','2026-01-01')")
    c.commit()
    c.close()
    out = tmp_path / "backups" / "with-run"
    create_backup(db_path=db, out_dir=out, lock=False)
    m = json.loads((out / "backup.json").read_text("utf-8"))
    assert m["run_id"] == "run-1" and m["snapshot_date"] == "2026-01-01"
    for bad_val in (None, "__missing__", "other-run"):
        bad = tmp_path / "backups" / f"with-run-bad-{bad_val}"
        if bad.exists():
            shutil.rmtree(bad)
        shutil.copytree(out, bad)
        mm = dict(m)
        if bad_val == "__missing__":
            mm.pop("run_id")
        else:
            mm["run_id"] = bad_val
        (bad / "backup.json").write_text(json.dumps(mm), encoding="utf-8")
        with pytest.raises(BackupError):
            bk.validate_backup(bad)


def test_restore_refuses_same_directory_shared_runtime_overwrite(tmp_path):
    backup = _valid_backup(tmp_path, "b-shared")
    live = tmp_path / "live.db"
    live.write_bytes(b"LIVE")
    runtime_state = tmp_path / ".sync_state.json"
    runtime_state.write_text('{"live": true}', encoding="utf-8")
    reports = tmp_path / "reports"
    reports.mkdir()
    report = reports / "data-quality.json"
    report.write_text('{"live": true}', encoding="utf-8")
    test_db = tmp_path / "test.db"
    test_db.write_bytes(b"TEST")
    before = {p: p.read_bytes() for p in (live, runtime_state, report, test_db)}
    with pytest.raises(BackupError, match="shared runtime|isolate"):
        restore_backup(backup, db_path=test_db)
    for p, data in before.items():
        assert p.read_bytes() == data
    # explicit isolated paths are accepted
    iso = tmp_path / "iso"
    iso.mkdir()
    restore_backup(
        backup, db_path=iso / "test.db",
        state_path=iso / ".sync_state.json",
        manifest_path=iso / ".publish_manifest.json",
        reports_dir=iso / "reports",
        conflicts_path=iso / "data_conflicts.json",
        manual_review_path=iso / "manual_review_queue.json",
    )
    assert (iso / "test.db").exists()
    assert runtime_state.read_text("utf-8") == '{"live": true}'


def test_restore_rejects_source_disappearing_during_staging(tmp_path, monkeypatch, caplog):
    backup = _valid_backup(tmp_path, "b-stage")
    target = tmp_path / "live" / "digidex.sqlite"
    target.parent.mkdir()
    target.write_bytes(b"LIVE-DB")
    report_src = backup / bk.CORE_FILES["report_json"]
    real_is_file = Path.is_file
    calls = {"n": 0}

    def flaky_is_file(self):
        if Path(self) == report_src:
            calls["n"] += 1
            if calls["n"] >= 2:  # validation passes; staging sees it vanish
                return False
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", flaky_is_file)
    with pytest.raises(BackupError, match="disappeared|invalid"):
        restore_backup(backup, db_path=target,
                       state_path=target.parent / ".sync_state.json",
                       manifest_path=target.parent / ".publish_manifest.json",
                       reports_dir=target.parent / "reports")
    assert target.read_bytes() == b"LIVE-DB"
    assert not list(target.parent.glob(".*.restore-*.tmp"))


def test_restore_commit_crash_recovered_from_journal(tmp_path):
    import subprocess
    import sys

    backup = _valid_backup(tmp_path, "b-crash")
    target = tmp_path / "live" / "digidex.sqlite"
    target.parent.mkdir()
    original = b"ORIGINAL-LIVE-SNAPSHOT"
    target.write_bytes(original)
    code = (
        "import os,sys\n"
        "sys.path.insert(0, os.getcwd())\n"
        "from pipeline.core import backup as bk\n"
        "real=os.replace\n"
        "def crash(src,dst):\n"
        "    real(src,dst)\n"
        "    if os.path.basename(dst).startswith('orig-'):\n"
        "        os._exit(9)\n"
        "bk.os.replace=crash\n"
        "bk.restore_backup(sys.argv[1], db_path=sys.argv[2], state_path=sys.argv[3],"
        " manifest_path=sys.argv[4], reports_dir=sys.argv[5])\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(backup), str(target),
         str(target.parent / ".sync_state.json"),
         str(target.parent / ".publish_manifest.json"),
         str(target.parent / "reports")],
        cwd=str(Path(__file__).resolve().parents[2]),
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 9, (proc.stdout, proc.stderr)
    journals = list(target.parent.glob(".digidex-restore-*.journal.json"))
    assert journals, "crash should leave a durable restore journal"
    # next public recovery/restore call detects and rolls back the original snapshot
    assert bk.recover_interrupted_restore(target) is True
    assert target.read_bytes() == original
    assert not list(target.parent.glob(".digidex-restore-*.journal.json"))
    assert not list(target.parent.glob(".digidex-rollback-*"))
    assert not list(target.parent.glob(".*.restore-*.tmp"))
