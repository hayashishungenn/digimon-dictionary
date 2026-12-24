"""validate-data: run data-quality checks and write reports.

Usage:
    uv run python scripts/validate_data.py [--db PATH] [--json PATH] [--reports-dir DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from pipeline.core.config import DB_PATH
from pipeline.core.manifest import manifest_path_for, read_manifest, write_manifest
from pipeline.validation.validator import run_and_write


def _refresh_manifest_report_hash(db_path: Path, report_path: Path, report: dict) -> None:
    """Keep the publish manifest's ``report_sha256`` current after a re-validation.

    Re-running validation on an unchanged DB rewrites ``data-quality.json``
    (new ``generated_at``), which would otherwise invalidate the manifest's
    report fingerprint and fail the publish gate. Only the manifest that
    describes this exact DB snapshot (same ``database_sha256``) is touched, and
    only when the canonical report beside the DB was written — a report sent
    elsewhere with ``--reports-dir`` never rewrites the manifest.
    """
    manifest_path = manifest_path_for(db_path)
    manifest = read_manifest(manifest_path)
    if not isinstance(manifest, dict):
        return
    db_sha = report.get("db_sha256")
    if not db_sha or manifest.get("database_sha256") != db_sha:
        return
    canonical = (db_path.parent / "reports" / "data-quality.json").resolve()
    if report_path.resolve() != canonical:
        return
    try:
        report_sha = hashlib.sha256(report_path.read_bytes()).hexdigest()
    except OSError:
        return
    if manifest.get("report_sha256") == report_sha:
        return
    manifest["report_sha256"] = report_sha
    try:
        write_manifest(manifest, manifest_path)
    except OSError as exc:
        print(f"warning: could not refresh manifest report_sha256: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_PATH, help="database to validate (default: data/digidex.sqlite)")
    ap.add_argument("--json", dest="json_path", type=Path, default=None)
    ap.add_argument("--reports-dir", dest="reports_dir", type=Path, default=None,
                    help="directory for data-quality.json/.md (default: <db dir>/reports)")
    args = ap.parse_args(argv)

    db_path = args.db
    if not db_path.is_file():
        # Never let sqlite3.connect() create an empty database file for a
        # missing target: fail loudly and leave the filesystem untouched.
        print(f"error: database not found: {db_path} (run sync_data.py first)", file=sys.stderr)
        return 2

    reports_dir = args.reports_dir or (db_path.parent / "reports")
    report = run_and_write(db_path, reports_dir=reports_dir)
    report_path = reports_dir / "data-quality.json"
    if args.json_path:
        args.json_path.parent.mkdir(parents=True, exist_ok=True)
        args.json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), "utf-8")
    _refresh_manifest_report_hash(db_path, report_path, report)
    ic = report["issue_counts"]
    print(f"issues: {ic['error']} errors / {ic['warning']} warnings / {ic['info']} info")
    print(f"reports written: {report_path}, {reports_dir / 'data-quality.md'}")
    return 1 if ic["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
