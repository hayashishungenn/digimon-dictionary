"""DigiDex FastAPI application.

Serves the canonical Digimon database to the SvelteKit frontend.
Database access is read-only via SQLite.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from pipeline.core.enums import Attribute, Level
from pipeline.core.schema import readonly_uri, write_uri

from . import queries

logger = logging.getLogger(__name__)

# Resolve DB path: allow override via DIGIDEX_DB env var (tests use a fixture).
# This file is at <root>/apps/api/main.py -> parents[2] is the repo root.
DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "digidex.sqlite"

# Local development origins. Never a permanent wildcard — see _cors_origins().
DEFAULT_CORS_ORIGINS = ["http://localhost:5173", "http://localhost:4173"]


def _db_path() -> Path:
    return Path(os.environ.get("DIGIDEX_DB", str(DEFAULT_DB_PATH)))


_LOCAL_REVIEW_ENVS = frozenset({"development", "dev", "local", "test"})
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _review_writes_enabled() -> bool:
    """Whether the unauthenticated review-resolve write endpoint is exposed.

    Default-deny (fail-closed): the endpoint is enabled ONLY when
      * ``DIGIDEX_ENV`` (trimmed, case-insensitive) is an explicit local/dev
        value — development | dev | local | test — or
      * ``DIGIDEX_ALLOW_REVIEW_WRITES`` is explicitly set to 1/true/yes/on
        (the deliberate opt-in for a trusted instance, including production).
    Unset, misspelled (``prod``), padded-only, or unknown environments stay
    closed. CORS is never the protection for a write endpoint: a non-browser
    client bypasses CORS entirely, so the server-side gate is authoritative.
    """
    env = os.environ.get("DIGIDEX_ENV", "").strip().lower()
    opt_in = os.environ.get("DIGIDEX_ALLOW_REVIEW_WRITES", "").strip().lower() in _TRUE_ENV_VALUES
    return env in _LOCAL_REVIEW_ENVS or opt_in


def _cors_origins() -> list[str]:
    """CORS allow-list from DIGIDEX_CORS_ORIGINS (comma-separated).

    - Unset: explicit localhost dev origins (no wildcard).
    - Set: use exactly those origins.
    - A literal "*" is refused unless DIGIDEX_ENV=development — the default
      posture never allows arbitrary origins (T5.2).
    """
    env = os.environ.get("DIGIDEX_ENV", "").strip().lower()
    raw = os.environ.get("DIGIDEX_CORS_ORIGINS", "").strip()
    if not raw:
        return list(DEFAULT_CORS_ORIGINS)
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if "*" in origins and env != "development":
        logger.warning(
            "DIGIDEX_CORS_ORIGINS contains '*' but DIGIDEX_ENV is not 'development'; "
            "refusing wildcard CORS"
        )
        return list(DEFAULT_CORS_ORIGINS)
    return origins


def _db_file_ready(db: Path) -> bool:
    """Cheap identity check for API requests: real non-empty SQLite file."""
    try:
        if not db.is_file() or db.stat().st_size < 16:
            return False
        with db.open("rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db_ready = _db_file_ready(_db_path())
    yield


app = FastAPI(title="DigiDex API", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# P3: compress JSON bodies (list/detail responses are the largest payloads).
# min_size keeps tiny error bodies uncompressed.
app.add_middleware(GZipMiddleware, minimum_size=1024)


def _etag_response(request: Request, conn, body: dict[str, Any]) -> Response:
    """JSON response with a dataset-derived ETag (P3).

    The validator changes only when the published snapshot changes, so an
    unchanged dataset yields 304s across restarts while a republish
    invalidates every cached response. Callers pass an open connection so the
    fingerprint read rides the same session (no extra connect).
    """
    etag = queries.dataset_fingerprint(conn)
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=60"})
    return JSONResponse(content=body, headers={"ETag": etag, "Cache-Control": "private, max-age=60"})


class _CountingConnection(sqlite3.Connection):
    """sqlite3.Connection subclass that counts statements and logs elapsed time
    when the request closes it — so every API request records how many SQL
    queries it ran and how long the DB session took (S1-3)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._digidex_queries = 0
        self._digidex_start = time.perf_counter()

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        self._digidex_queries += 1
        return super().execute(sql, *args, **kwargs)

    def close(self) -> None:
        elapsed = (time.perf_counter() - self._digidex_start) * 1000
        logger.info("api db session: %d SQL in %.1f ms", self._digidex_queries, elapsed)
        super().close()


def _open_readonly(db: Path) -> _CountingConnection:
    # Percent-encoded file:/// URI: paths containing '#', '?', '%' or spaces
    # must not be misparsed as URI fragments/queries/escapes.
    conn: _CountingConnection | None = None
    try:
        conn = sqlite3.connect(readonly_uri(db), uri=True, factory=_CountingConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    except BaseException:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        raise


def _open_write(db: Path) -> _CountingConnection:
    # mode=rw (never mode=rwc): a path that vanished between the existence
    # check and connect must fail instead of silently creating an empty DB.
    conn: _CountingConnection | None = None
    try:
        conn = sqlite3.connect(write_uri(db), uri=True, factory=_CountingConnection, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn
    except BaseException:
        # PRAGMA/connect failures must not leak an open SQLite handle.
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        raise


def _db() -> Any:
    db = _db_path()
    if not db.exists():
        raise HTTPException(503, "Dataset not synced yet. Run `uv run python scripts/sync_data.py`.")
    try:
        if db.is_file() and db.stat().st_size == 0:
            raise HTTPException(503, "Database file is empty; run `uv run python scripts/sync_data.py`.")
    except OSError:
        raise HTTPException(503, "Database file is unreadable.") from None
    # A non-empty corrupt file is opened as before so the stable JSON 500
    # handler reports "database query failed" (existing contract); writes use
    # _db_write's stricter header/identity gate.
    try:
        return _open_readonly(db)
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "unable to open" in msg or "locked" in msg or "busy" in msg:
            raise HTTPException(503, "Database is unavailable; retry shortly.") from None
        raise


def _db_write() -> Any:
    """Writable connection for the review-resolve endpoint (S1-1).

    The API is otherwise read-only; only a human marking a review item
    resolved/wontfix writes, and that goes through the pipeline's normal
    SQLite pragmas (WAL, foreign keys). The target must already exist and be a
    real SQLite file; it is opened mode=rw so a TOCTOU disappearance can never
    create an empty database. Lock/missing errors map to 409/503.
    """
    db = _db_path()
    # Validate -> open is a race window: bind the verified file identity
    # (device/inode) to the opened connection and retry if the path was swapped.
    for _attempt in range(2):
        if not db.is_file():
            raise HTTPException(503, "Dataset not synced yet. Run `uv run python scripts/sync_data.py`.")
        if not _db_file_ready(db):
            raise HTTPException(503, "Database file is empty or not a valid SQLite database.")
        try:
            before = db.stat()
        except OSError:
            raise HTTPException(503, "Database is unavailable; retry shortly.") from None
        try:
            conn = _open_write(db)
        except sqlite3.Error as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                raise HTTPException(409, "Database is busy; retry shortly.") from exc
            raise HTTPException(503, "Database is unavailable; retry shortly.") from exc
        try:
            after = db.stat()
        except OSError:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise HTTPException(503, "Database is unavailable; retry shortly.") from None
        if (
            getattr(before, "st_dev", None) == getattr(after, "st_dev", None)
            and getattr(before, "st_ino", None) == getattr(after, "st_ino", None)
        ):
            return conn
        try:
            conn.close()
        except sqlite3.Error:
            pass
    raise HTTPException(503, "Database file changed during open; retry shortly.")


def _validate_filter_enum(value: str | None, allowed: set[str], name: str) -> None:
    if value is not None and value not in allowed:
        raise HTTPException(422, f"invalid {name}: {value!r}")


_LEVEL_VALUES = {lv.value for lv in Level}
_ATTRIBUTE_VALUES = {attr.value for attr in Attribute}


_MAX_SQLITE_INT = 2**63 - 1
_MAX_ID_TOKEN_LEN = 19  # 2**63 - 1 has 19 decimal digits


def _parse_id_tokens(ids: str, *, limit: int = 500) -> list[int]:
    """Parse comma-separated non-negative SQLite-safe ids, capped at `limit`.

    Tokens are validated by length/range BEFORE int()/SQL binding: a 5000-digit
    token would raise ValueError (int max-str-digits) and a 25-digit token would
    raise OverflowError when bound to SQLite — both used to surface as 500s.
    Invalid tokens are dropped (P2-04); parsing stops once `limit` valid ids are
    collected so a huge input string is never fully materialized.
    """
    out: list[int] = []
    for token in ids.split(","):
        text = token.strip()
        if not text or len(text) > _MAX_ID_TOKEN_LEN:
            continue
        if not (text.isascii() and text.isdigit()):
            continue
        value = int(text)
        if value > _MAX_SQLITE_INT:
            continue
        out.append(value)
        if len(out) >= limit:
            break
    return out


def _csv_cell(value: Any) -> str:
    """Spreadsheet-safe CSV cell: neutralise formula prefixes with a quote."""
    if value is None:
        return ""
    text = str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


_IMAGE_MEDIA_TYPES = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
})


def _safe_remote_image_url(url: str | None) -> bool:
    """Only http(s) URLs with a host may be used as an image redirect target."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _thumb_servable(item: dict[str, Any]) -> str | None:
    """Turn the stored local thumbnail path into a servable API path.

    ``digimon.thumbnail`` holds the local cache path (data/images/thumbs/...);
    the API exposes it as ``/api/images/<id>/thumbnail`` so the frontend can
    load it without knowing the filesystem. Returns None when no thumbnail was
    derived (the UI then falls back to the main image / placeholder)."""
    if item.get("thumbnail"):
        return f"/api/images/{item['id']}/thumbnail"
    return None


# image types the /api/images/{ident}/{kind} endpoint serves.
_IMAGE_KINDS = {"main_image", "thumbnail"}


# Stable error responses: never leak absolute paths or SQLite internals (T5.10).
@app.exception_handler(sqlite3.Error)
async def _sqlite_error_handler(request, exc):
    logger.warning("sqlite error on %s: %s", request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "database query failed"})


@app.exception_handler(Exception)
async def _generic_error_handler(request, exc):
    logger.warning("unhandled error on %s: %r", request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "internal server error"})


# --------------------------------------------------------------------------
# meta
# --------------------------------------------------------------------------
@app.get("/api/health")
def health() -> dict[str, Any]:
    # Deliberately no db_path / absolute filesystem info (T5.1).
    return {
        "ok": True,
        "db_ready": _db_file_ready(_db_path()),
        "service": "digidex-api",
    }


@app.get("/api/meta")
def meta(request: Request) -> Response:
    conn = _db()
    try:
        body = {
            "snapshot": queries.get_snapshot(conn),
            "counts": queries.get_counts(conn),
            "levels": [
                {"value": lv.value, "label_zh": lv.label_zh, "label_en": lv.label_en}
                for lv in Level
            ],
            "attributes": [
                {"value": a.value, "label_zh": a.label_zh, "label_en": a.label_en}
                for a in Attribute
            ],
            "types": queries.list_types(conn),
            "fields": queries.list_fields(conn),
            "groups": queries.list_groups(conn),
        }
        return _etag_response(request, conn, body)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# digimon list / detail
# --------------------------------------------------------------------------
@app.get("/api/digimon")
def list_digimon(
    request: Request,
    level: str | None = None,
    attribute: str | None = None,
    type: str | None = Query(default=None, alias="type"),
    field: str | None = None,
    group: str | None = None,
    x_antibody: bool | None = None,
    official: str | None = Query(default="all", pattern="^(all|official|extended)$"),
    sort: str = Query(default="name", pattern="^(name|zh|id|debut|recent|level)$"),
    order: str = Query(default="asc", pattern="^(asc|desc)$"),
    limit: int = Query(default=60, ge=1, le=300),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> Response:
    _validate_filter_enum(level, _LEVEL_VALUES, "level")
    _validate_filter_enum(attribute, _ATTRIBUTE_VALUES, "attribute")
    conn = _db()
    try:
        items = queries.list_digimon(
            conn,
            level=level,
            attribute=attribute,
            type_name=type,
            field=field,
            group=group,
            x_antibody=x_antibody,
            official=official if official != "all" else None,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )
        total = queries.count_digimon(
            conn,
            level=level,
            attribute=attribute,
            type_name=type,
            field=field,
            group=group,
            x_antibody=x_antibody,
            official=official if official != "all" else None,
        )
        for it in items:
            it["thumbnail"] = _thumb_servable(it)
        return _etag_response(request, conn, {"items": items, "total": total, "limit": limit, "offset": offset})
    finally:
        conn.close()


@app.get("/api/digimon/by-id")
def digimon_by_ids(ids: str = Query(..., description="comma-separated digimon ids")) -> dict[str, Any]:
    """List items for a specific set of ids (UI favorites page, S0/S1).

    Returns only ids that exist, in the requested order. Keeps the favorites
    page from fetching full details for a whole list (UI-P0-1). Registered
    before ``/api/digimon/{ident}`` so ``by-id`` is not captured as an ident.
    """
    # ASCII-only digit tokens, length/range-bounded so huge ids can never crash
    # int() or SQLite binding; parsing stops after 500 valid ids (P2-04 / D3).
    id_list = _parse_id_tokens(ids, limit=500)
    conn = _db()
    try:
        items = queries.list_by_ids(conn, id_list)
        for it in items:
            it["thumbnail"] = _thumb_servable(it)
        return {"items": items}
    finally:
        conn.close()


@app.get("/api/digimon/{ident}")
def digimon_detail(
    ident: str,
    request: Request,
    include_evolution: bool = Query(default=True),
) -> Response:
    conn = _db()
    try:
        base = queries.get_digimon(conn, ident)
        if not base:
            raise HTTPException(404, f"Unknown digimon: {ident}")
        detail = queries.get_digimon_full(conn, base["id"], include_evolution=include_evolution)
        detail["thumbnail"] = _thumb_servable(detail)
        return _etag_response(request, conn, detail)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------
@app.get("/api/search")
def search(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    level: str | None = None,
    attribute: str | None = None,
    type: str | None = Query(default=None, alias="type"),
    field: str | None = None,
    group: str | None = None,
    x_antibody: bool | None = None,
    official: str | None = Query(default=None, pattern="^(official|extended)$"),
) -> dict[str, Any]:
    """Keyword search with P4 filter superposition + pagination.

    ``count`` remains the number of items on this page (existing clients);
    ``total`` is the full filtered hit count and ``offset``/``limit`` echo
    the page window. With no filters and offset=0 the items are identical
    to the pre-P4 contract.
    """
    _validate_filter_enum(level, _LEVEL_VALUES, "level")
    _validate_filter_enum(attribute, _ATTRIBUTE_VALUES, "attribute")
    conn = _db()
    try:
        filters = dict(level=level, attribute=attribute, type_name=type,
                       field=field, group=group, x_antibody=x_antibody,
                       official=official)
        items, total = queries.search_page(conn, q, limit=limit, offset=offset, **filters)
        for it in items:
            it["thumbnail"] = _thumb_servable(it)
        return {"query": q, "items": items, "count": len(items),
                "total": total, "limit": limit, "offset": offset}
    finally:
        conn.close()


# --------------------------------------------------------------------------
# sub-resources
# --------------------------------------------------------------------------
@app.get("/api/digimon/{ident}/evolution")
def digimon_evolution(ident: str, request: Request, depth: int = Query(default=1, ge=1, le=3)) -> Response:
    """Local evolution neighbourhood. depth is bounded to 1..3 (P0-1): the
    server rejects anything outside that range so a request can never ask the
    traversal to blow up. Large graphs are additionally budgeted server-side
    and marked ``truncated`` — never returned in full."""
    conn = _db()
    try:
        base = queries.get_digimon(conn, ident)
        if not base:
            raise HTTPException(404, f"Unknown digimon: {ident}")
        return _etag_response(request, conn, queries.get_evolution(conn, base["id"], depth=depth))
    finally:
        conn.close()


@app.get("/api/digimon/{ident}/skills")
def digimon_skills(ident: str) -> list[dict[str, Any]]:
    conn = _db()
    try:
        base = queries.get_digimon(conn, ident)
        if not base:
            raise HTTPException(404, f"Unknown digimon: {ident}")
        return queries.get_skills(conn, base["id"])
    finally:
        conn.close()


@app.get("/api/digimon/{ident}/aliases")
def digimon_aliases(ident: str) -> list[dict[str, Any]]:
    conn = _db()
    try:
        base = queries.get_digimon(conn, ident)
        if not base:
            raise HTTPException(404, f"Unknown digimon: {ident}")
        return queries.get_aliases(conn, base["id"])
    finally:
        conn.close()


@app.get("/api/digimon/{ident}/relations")
def digimon_relations(ident: str) -> list[dict[str, Any]]:
    conn = _db()
    try:
        base = queries.get_digimon(conn, ident)
        if not base:
            raise HTTPException(404, f"Unknown digimon: {ident}")
        return queries.get_relations(conn, base["id"])
    finally:
        conn.close()


@app.get("/api/groups/{group_name}")
def group_detail(group_name: str) -> dict[str, Any]:
    conn = _db()
    try:
        members = queries.group_members(conn, group_name)
        if not members:
            raise HTTPException(404, f"Unknown group: {group_name}")
        for m in members:
            m["thumbnail"] = _thumb_servable(m)
        return {"name": group_name, "members": members, "count": len(members)}
    finally:
        conn.close()


# --------------------------------------------------------------------------
# manual review workflow (S1-1): filter, resolve, export, stats
# --------------------------------------------------------------------------
class ResolveReviewRequest(BaseModel):
    status: str = Field(pattern="^(resolved|wontfix)$")
    note: str = Field(min_length=1, description="explanation — wontfix ≠ fact verified")


@app.get("/api/review")
def list_review(
    status: str = Query(default="open", pattern="^(open|resolved|wontfix)$"),
    entity_type: str | None = None,
    q: str | None = None,
    category: str | None = Query(default=None, pattern="^(external_target|matching_failure|conflict|wikitext|other)$"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=1_000_000),
) -> dict[str, Any]:
    conn = _db()
    try:
        items = queries.list_review_items(
            conn, status=status, entity_type=entity_type, q=q,
            category=category, limit=limit, offset=offset,
        )
        total = queries.count_review_items(
            conn, status=status, entity_type=entity_type, q=q, category=category,
        )
        return {"items": items, "total": total, "limit": limit, "offset": offset}
    finally:
        conn.close()


@app.get("/api/review/stats")
def review_stats() -> dict[str, Any]:
    conn = _db()
    try:
        return queries.review_stats(conn)
    finally:
        conn.close()


@app.get("/api/review/export")
def review_export(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    status: str = Query(default="open", pattern="^(open|resolved|wontfix)$"),
    entity_type: str | None = None,
    q: str | None = None,
    category: str | None = Query(default=None, pattern="^(external_target|matching_failure|conflict|wikitext|other)$"),
) -> Response:
    """Export the review queue as JSON or CSV. Read-only — never deletes.
    Refuses with 413 when the result would exceed the export cap, rather than
    silently truncating (P2-03)."""
    EXPORT_CAP = 10_000
    conn = _db()
    try:
        total = queries.count_review_items(
            conn, status=status, entity_type=entity_type, q=q, category=category,
        )
        if total > EXPORT_CAP:
            raise HTTPException(
                413,
                f"review queue export would be {total} rows (cap {EXPORT_CAP}); "
                "narrow the filter (status/entity-type/q) or raise EXPORT_CAP",
            )
        items = queries.list_review_items(
            conn, status=status, entity_type=entity_type, q=q, category=category, limit=EXPORT_CAP,
        )
        if format == "csv":
            import csv as _csv
            import io as _io

            buf = _io.StringIO()
            writer = _csv.writer(buf)
            writer.writerow(["id", "entity_type", "entity_id", "category", "status", "reason",
                             "detail", "created_at", "resolved_at", "run_id", "note"])
            for it in items:
                writer.writerow([
                    _csv_cell(it["id"]), _csv_cell(it["entity_type"]), _csv_cell(it["entity_id"]),
                    _csv_cell(it["category"]), _csv_cell(it["status"]), _csv_cell(it["reason"]),
                    _csv_cell(json.dumps(it["detail"], ensure_ascii=False)),
                    _csv_cell(it["created_at"]), _csv_cell(it["resolved_at"]),
                    _csv_cell(it["run_id"]), _csv_cell(it["note"]),
                ])
            return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": "attachment; filename=review_queue.csv"})
        return JSONResponse({"items": items, "count": len(items)})
    finally:
        conn.close()


@app.post("/api/review/{review_id}/resolve")
def resolve_review(review_id: int, body: ResolveReviewRequest) -> dict[str, Any]:
    if not _review_writes_enabled():
        raise HTTPException(
            403,
            "review writes are disabled on this instance "
            "(set DIGIDEX_ALLOW_REVIEW_WRITES=1 to enable)",
        )
    # Review writes must serialize with the sync pipeline: a rebuild preserves
    # resolved/wontfix items from the live DB, so a resolution made mid-sync
    # could otherwise be lost when the candidate replaces the DB (P1-01).
    from pipeline.core.lock import SyncLockError, db_lock_path, sync_lock
    from pipeline.core.manifest import stamp_db_hash

    db = _db_path()
    try:
        with sync_lock(db_lock_path(db)):
            conn = _db_write()
            try:
                try:
                    row = queries.resolve_review_item(conn, review_id, status=body.status, note=body.note)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" in msg or "busy" in msg:
                        raise HTTPException(409, "Database is busy; retry shortly.") from exc
                    raise HTTPException(503, "Database is unavailable; retry shortly.") from exc
                if row is None:
                    raise HTTPException(404, f"no open review item #{review_id}")
            finally:
                conn.close()
            # The write changed the published DB bytes; refresh the manifest +
            # report db_sha so diagnose/publish gates keep describing the live DB
            # (a failure here does not undo the committed human decision).
            try:
                stamp_db_hash(db)
            except (OSError, ValueError) as exc:
                logger.warning("review resolve committed but hash refresh failed: %s", exc)
            return row
    except SyncLockError:
        raise HTTPException(409, "a sync is in progress; retry after it finishes") from None


# --------------------------------------------------------------------------
# images (P0-3): serve the local cached main/thumbnail art.
# --------------------------------------------------------------------------
@app.get("/api/images/{ident}/{kind}")
def digimon_image(ident: str, kind: str):
    """Serve a digimon's cached image.

    ``kind`` is ``main_image`` or ``thumbnail``. The local cache under
    data/images/ is served when present; otherwise the request redirects to the
    source URL (the browser loads it); a digimon with no image at all returns
    404, and the frontend renders a placeholder with its data/source status.
    """
    if kind not in _IMAGE_KINDS:
        raise HTTPException(400, "kind must be main_image or thumbnail")
    from pipeline.core.images import image_cache_root, resolve_cached_path

    conn = _db()
    try:
        base = queries.get_digimon(conn, ident)
        if not base:
            raise HTTPException(404, f"Unknown digimon: {ident}")
        digimon_id = base["id"]
        row = conn.execute(
            """SELECT remote_url, local_path, download_status, content_type, license_note
               FROM digimon_image WHERE digimon_id=? AND image_type=?
               ORDER BY id LIMIT 1""",
            [digimon_id, kind],
        ).fetchone()
        if row is None:
            # no image of the requested type — fall back to the main art
            row = conn.execute(
                """SELECT remote_url, local_path, download_status, content_type, license_note
                   FROM digimon_image WHERE digimon_id=? AND image_type='main_image'
                   ORDER BY id LIMIT 1""",
                [digimon_id],
            ).fetchone()
            if row is None:
                raise HTTPException(404, "no image for this digimon")
        license_note = (row["license_note"] or "").strip() if "license_note" in row.keys() else ""
        _confirmed = bool(license_note) and license_note.lower() not in ("unknown", "unverified", "none")
        if _confirmed:
            _img_headers = {"Cache-Control": "private, max-age=86400"}
        else:
            _img_headers = {"Cache-Control": "no-store"}
        local = row["local_path"]
        if local:
            # P0-1: resolve against the cache root derived from THIS db (never
            # CWD, never config.IMAGES_DIR) and enforce containment. A stale
            # legacy absolute path is rebased when it maps under the root.
            cache_root = image_cache_root(_db_path())
            path = resolve_cached_path(cache_root, local)
            if path is not None and path.is_file():
                media_base = (row["content_type"] or "").split(";")[0].strip().lower()
                if media_base in _IMAGE_MEDIA_TYPES:
                    headers = {**_img_headers, "X-Content-Type-Options": "nosniff"}
                    return FileResponse(path, media_type=media_base, headers=headers)
                # Unknown/unsafe MIME (e.g. text/html, image/svg+xml): never render
                # inline; serve as an opaque attachment with nosniff.
                headers = {
                    **_img_headers,
                    "X-Content-Type-Options": "nosniff",
                    "Content-Disposition": 'attachment; filename="image.bin"',
                }
                return FileResponse(path, media_type="application/octet-stream", headers=headers)
        if _safe_remote_image_url(row["remote_url"]):
            # local cache missing (e.g. not yet downloaded) — load the source URL
            headers = {**_img_headers, "X-Content-Type-Options": "nosniff"}
            return RedirectResponse(row["remote_url"], headers=headers)
        raise HTTPException(404, "image not available")
    finally:
        conn.close()
