"""diagnose: read-only local health summary for DigiDex.

Prints the Python/Node/uv/npm versions, the database path + snapshot +
counts + image status, and the most recent sync run — everything a user needs
to know "is my local install current and healthy?" without hunting logs.

SECURITY (S1-4): this script NEVER prints tokens, cookies, environment
variables, or anything from `.env`. It only reads explicit facts from the DB,
the publish manifest, and a fixed set of version commands.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from pipeline.core.config import DB_PATH, IMAGES_DIR
from pipeline.core.manifest import consistency_report, manifest_path_for, read_manifest


def _is_bad_stored_path(value: str) -> bool:
    """P0-1 contract check (local copy; P0-1 moves it to pipeline.core.images):
    a stored image path must be cache-root-relative or NULL — never a drive
    letter, UNC, OS-absolute, '..' traversal, or a 'data/images/' prefix."""
    if not value:
        return False
    if value.startswith(("\\\\", "//")):
        return True
    if len(value) > 1 and value[1] == ":":
        return True
    if value.startswith("/"):
        return True
    if ".." in value.replace("\\", "/").split("/"):
        return True
    if value.replace("\\", "/").startswith("data/images/"):
        return True
    return False


def _run(cmd: list[str]) -> str:
    exe = cmd[0]
    # Always pass the fully-resolved path: on Windows `shutil.which('npm')`
    # honors PATHEXT and returns `...\npm.CMD`, but CreateProcess cannot resolve
    # the extensionless name, so subprocess would raise FileNotFoundError even
    # though npm is installed (P3). `.cmd` shims resolve fine by full path.
    resolved = shutil.which(exe)
    if resolved is None and os.name == "nt":
        resolved = shutil.which(exe + ".cmd")
    if resolved:
        cmd = [resolved, *cmd[1:]]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                             encoding="utf-8", errors="replace")
        return (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr) else "?"
    except (OSError, subprocess.SubprocessError):
        return "(not found)"


def _db_info(db: Path) -> dict:
    if not db.exists():
        return {"exists": False}
    info: dict = {"exists": True, "size_bytes": db.stat().st_size}
    try:
        from pipeline.core.schema import readonly_uri

        conn = sqlite3.connect(readonly_uri(db), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            info["schema_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
            info["integrity_ok"] = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            snap = conn.execute(
                "SELECT snapshot_date, official_count, extended_count, total_count "
                "FROM snapshot ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if snap:
                info["snapshot_date"] = snap["snapshot_date"]
                info["counts"] = {
                    "official": snap["official_count"], "extended": snap["extended_count"],
                    "total": snap["total_count"],
                }
            img = conn.execute(
                "SELECT download_status, COUNT(*) c FROM digimon_image GROUP BY download_status"
            ).fetchall()
            info["images_by_status"] = {r["download_status"]: r["c"] for r in img}
            img_missing = conn.execute(
                "SELECT COUNT(*) FROM digimon WHERE main_image IS NULL OR TRIM(main_image)=''"
            ).fetchone()[0]
            info["digimon_without_main_image"] = img_missing
            # P0-1 image path contract: local_path / thumbnails must be cache-root
            # RELATIVE (or NULL). Count violations so the baseline can prove the
            # migration converged.
            abs_paths = 0
            total_paths = 0
            for (local_path,) in conn.execute(
                "SELECT local_path FROM digimon_image WHERE local_path IS NOT NULL"
            ).fetchall():
                total_paths += 1
                if _is_bad_stored_path(local_path):
                    abs_paths += 1
            thumb_rows = conn.execute(
                "SELECT COUNT(*) FROM digimon_image WHERE image_type='thumbnail'"
            ).fetchone()[0]
            digi_thumbs = conn.execute(
                "SELECT COUNT(*) FROM digimon WHERE thumbnail IS NOT NULL AND TRIM(thumbnail) != ''"
            ).fetchone()[0]
            info["image_path_contract"] = {
                "absolute_local_paths": abs_paths,
                "relative_local_paths": total_paths - abs_paths,
                "thumbnails_in_db": thumb_rows,
                "digimon_with_thumbnail": digi_thumbs,
            }
            run = conn.execute(
                "SELECT run_id, status, sources, snapshot_date, started_at, finished_at "
                "FROM sync_run ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
            if run:
                info["last_sync"] = dict(run)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        info["error"] = str(exc)
    return info


def _report_matches_db(db_path: Path, db: dict) -> bool | None:
    """True when the target database's own quality report matches it (P2-01).

    The report is looked up next to the database being diagnosed
    (``<db dir>/reports/data-quality.json``), never a global reports directory,
    so diagnosing a backup/copy is compared against the matching snapshot's
    report. Returns None when there is no report for this database to compare."""
    report_path = Path(db_path).parent / "reports" / "data-quality.json"
    if not report_path.exists() or not db.get("exists"):
        return None
    try:
        report_sha = json.loads(report_path.read_text("utf-8")).get("db_sha256")
    except ValueError:
        return False
    import hashlib

    try:
        db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    except OSError:
        return None
    return report_sha == db_sha


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DigiDex local health summary (read-only)")
    ap.add_argument("--json", action="store_true", help="emit JSON")
    ap.add_argument("--db", type=str, default=str(DB_PATH),
                    help="database to inspect (default: data/digidex.sqlite)")
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    manifest = read_manifest(manifest_path_for(db_path)) or {}
    db = _db_info(db_path)

    report = {
        "versions": {
            "python": _run([sys.executable, "--version"]),
            "uv": _run(["uv", "--version"]),
            "node": _run(["node", "--version"]),
            "npm": _run(["npm", "--version"]),
            "platform": platform.platform(),
        },
        "database": {
            "path": str(db_path),
            "exists": db.get("exists"),
            "size_bytes": db.get("size_bytes"),
            "schema_version": db.get("schema_version"),
            "integrity_ok": db.get("integrity_ok"),
            "snapshot_date": db.get("snapshot_date"),
            "counts": db.get("counts"),
            "images_by_status": db.get("images_by_status"),
            "digimon_without_main_image": db.get("digimon_without_main_image"),
            "image_path_contract": db.get("image_path_contract"),
        },
        "last_sync": db.get("last_sync"),
        "publish_manifest": {
            "run_id": manifest.get("run_id"),
            "snapshot_date": manifest.get("snapshot_date"),
            "schema_version": manifest.get("schema_version"),
            "image_stage": manifest.get("image_stage"),
            "state_committed": manifest.get("state_committed"),
            "is_incremental_baseline": manifest.get("is_incremental_baseline"),
        },
        "image_cache_dir": str(IMAGES_DIR),
        "quality_report_matches_db": _report_matches_db(db_path, db),
        "manifest_consistency": consistency_report(db_path),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    v = report["versions"]
    print(f"versions:  python {v['python']}  uv {v['uv']}  node {v['node']}  npm {v['npm']}")
    d = report["database"]
    print(f"database:  {d['path']}  exists={d['exists']}  size={d['size_bytes']} bytes")
    if not d["exists"]:
        print("  (not synced yet — run: uv run python scripts/sync_data.py)")
        return 0
    print(f"  schema v{d['schema_version']}  integrity={'ok' if d['integrity_ok'] else 'FAILED'}")
    if d.get("snapshot_date"):
        c = d["counts"] or {}
        print(f"  snapshot {d['snapshot_date']}  total={c.get('total')} "
              f"official={c.get('official')} extended={c.get('extended')}")
    if d.get("images_by_status"):
        print(f"  images: {json.dumps(d['images_by_status'], ensure_ascii=False)}  "
              f"without_main_image={d['digimon_without_main_image']}")
    pc = d.get("image_path_contract")
    if pc is not None:
        print(f"  image paths: abs={pc['absolute_local_paths']} rel={pc['relative_local_paths']} "
              f"(contract: relative or NULL)  thumbnails_in_db={pc['thumbnails_in_db']} "
              f"digimon_with_thumbnail={pc['digimon_with_thumbnail']}")
    ls = report["last_sync"]
    if ls:
        print(f"last sync: run {ls['run_id']} status={ls['status']} sources={ls['sources']} "
              f"snapshot={ls.get('snapshot_date')} started={ls.get('started_at')} finished={ls.get('finished_at')}")
    m = report["publish_manifest"]
    if m["run_id"]:
        print(f"manifest:  run {m['run_id']} snapshot={m['snapshot_date']} "
              f"schema=v{m['schema_version']} "
              f"image_stage={m['image_stage']} state_committed={m['state_committed']} "
              f"baseline={m['is_incremental_baseline']}")
    else:
        print("manifest:  (none — run a publish to create one)")
    mc = report["manifest_consistency"]
    if mc.get("manifest_present"):
        print(f"consistency: db={mc['database_sha256_matches_db']} "
              f"report_sha={mc['report_sha256_matches_report']} "
              f"report_db_sha={mc['report_db_sha256_matches_db']} "
              f"schema_v={mc['schema_version_matches_db']} "
              f"image_stage={mc['image_stage']} state_committed={mc['state_committed']}")
    print(f"images:    {report['image_cache_dir']} (local cache, not committed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
