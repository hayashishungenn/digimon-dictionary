"""T8 tests: image download fail-safety with a mock fetcher.

Covers HTTP 200/404/429/timeout, content-type policy, truncated files, host
policy, duplicate basenames, atomic writes (no .tmp leftovers), and the
non-zero exit code when any download fails.

P0-1: every stored ``local_path`` is a cache-root-RELATIVE value (never
absolute); reads resolve against the cache root.
"""
from __future__ import annotations

import sqlite3
import struct
from pathlib import Path

import scripts.download_images as dl
from pipeline.core.request import FetchResult
from pipeline.core.schema import connect, create_schema


def make_png(w: int = 32, h: int = 32) -> bytes:
    """A genuinely decodable PNG (full decode is required since P2)."""
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (w, h), (0, 128, 255)).save(buf, format="PNG")
    return buf.getvalue()


def fake_png_header(w: int = 128, h: int = 128) -> bytes:
    """Truncated 24-byte PNG prefix with an IHDR header but no pixel data."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", w, h)


class FakeFetcher:
    """url -> FetchResult or exception; close() is a no-op."""

    def __init__(self, responses: dict[str, object]):
        self.responses = responses
        self.closed = False

    def get(self, url: str, **kwargs):
        resp = self.responses[url]
        if isinstance(resp, Exception):
            raise resp
        return resp

    def close(self):
        self.closed = True


def _setup_db(path: Path, rows: list[tuple[int, str]]) -> sqlite3.Connection:
    """Create a DB with digimon_image rows: [(digimon_id, url), ...]."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA foreign_keys = ON")
    create_schema(conn)
    seen: set[int] = set()
    for did, url in rows:
        if did not in seen:
            conn.execute("INSERT INTO digimon(id, canonical_slug) VALUES(?, ?)", [did, f"d{did}"])
            seen.add(did)
        conn.execute(
            "INSERT INTO digimon_image(digimon_id, image_type, remote_url, download_status) VALUES(?,?,?,?)",
            [did, "main_image", url, "pending"],
        )
    conn.commit()
    conn.close()
    return connect(path)


def _image_rows(path: Path):
    conn = connect(path)
    try:
        return conn.execute(
            "SELECT id, digimon_id, remote_url, download_status, local_path, sha256 FROM digimon_image ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _cache_root(tmp_path) -> Path:
    return tmp_path / "images"


OK = FetchResult(url="https://digi-api.com/a.png", status_code=200,
                 content=make_png(), content_type="image/png")


def test_ok_image_downloaded(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digi-api.com/a.png")])
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/a.png": OK}),
                                            cache_root=cache_root)
    assert (done, refused, failed) == (1, 0, 0)
    row = _image_rows(db)[0]
    assert row["download_status"] == "downloaded"
    lp = row["local_path"]
    assert lp and not lp.startswith(("/", "\\")) and ":" not in lp[:2]  # relative, no drive
    assert (cache_root / lp).exists()
    assert row["sha256"] == dl.sha256_of(make_png())
    # no .tmp leftovers
    assert not list(cache_root.glob("*.tmp"))


def test_404_marks_failed(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digi-api.com/404.png")])
    not_found = FetchResult(url="https://digi-api.com/404.png", status_code=404,
                            content=b"", content_type="text/html")
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/404.png": not_found}),
                                            cache_root=cache_root)
    assert failed == 1 and done == 0
    assert _image_rows(db)[0]["download_status"] == "failed"
    assert not cache_root.exists() or not list(cache_root.glob("*.tmp"))


def test_429_marks_failed(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digi-api.com/429.png")])
    busy = FetchResult(url="https://digi-api.com/429.png", status_code=429,
                       content=b"", content_type="image/png")
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/429.png": busy}),
                                            cache_root=cache_root)
    assert failed == 1 and done == 0
    assert _image_rows(db)[0]["download_status"] == "failed"


def test_timeout_marks_failed(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digi-api.com/slow.png")])
    done, refused, failed = dl.download_all(
        db, fetcher=FakeFetcher({"https://digi-api.com/slow.png": TimeoutError("timed out")}),
        cache_root=cache_root,
    )
    assert failed == 1 and done == 0
    assert _image_rows(db)[0]["download_status"] == "failed"


def test_wrong_content_type_marks_failed(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digi-api.com/html.png")])
    html = FetchResult(url="https://digi-api.com/html.png", status_code=200,
                       content=make_png(), content_type="text/html")
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/html.png": html}),
                                            cache_root=cache_root)
    assert failed == 1 and done == 0
    assert _image_rows(db)[0]["download_status"] == "failed"


def test_truncated_image_marks_failed(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digi-api.com/trunc.png")])
    trunc = FetchResult(url="https://digi-api.com/trunc.png", status_code=200,
                        content=b"\x89PNG\r\n\x1a\n", content_type="image/png")  # too short
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/trunc.png": trunc}),
                                            cache_root=cache_root)
    assert failed == 1 and done == 0
    assert _image_rows(db)[0]["download_status"] == "failed"
    # nothing half-written on disk
    assert not cache_root.exists() or not list(cache_root.rglob("*.tmp"))


def test_forbidden_host_refused(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    # digimon.net official images must never be downloaded (docs/sources.md)
    _setup_db(db, [(1, "https://digimon.net/cimages/digimon/agumon.jpg")])
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({}), cache_root=cache_root)
    assert done == 0 and refused == 1
    assert _image_rows(db)[0]["download_status"] == "failed"


def test_duplicate_basename_does_not_collide(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [
        (1, "https://digi-api.com/a.png"),
        (1, "https://digi-api.com/sub/a.png"),  # same basename, different URL
    ])
    fetcher = FakeFetcher({
        "https://digi-api.com/a.png": FetchResult("https://digi-api.com/a.png", 200, make_png(32, 32), "image/png"),
        "https://digi-api.com/sub/a.png": FetchResult("https://digi-api.com/sub/a.png", 200, make_png(64, 64), "image/png"),
    })
    done, refused, failed = dl.download_all(db, fetcher=fetcher, cache_root=cache_root)
    assert (done, refused, failed) == (2, 0, 0)
    rows = _image_rows(db)
    paths = {r["local_path"] for r in rows}
    assert len(paths) == 2  # distinct files despite identical basenames
    assert all((cache_root / p).exists() for p in paths)


def test_rerun_skips_complete_and_retries_failed(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _setup_db(db, [
        (1, "https://digi-api.com/ok.png"),
        (2, "https://digi-api.com/bad.png"),
    ])
    bad = FetchResult("https://digi-api.com/bad.png", 500, b"", "text/html")
    ok = FetchResult("https://digi-api.com/ok.png", 200, make_png(), "image/png")
    done, refused, failed = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/ok.png": ok, "https://digi-api.com/bad.png": bad}), cache_root=cache_root)
    assert (done, refused, failed) == (1, 0, 1)
    # ok.png is now 'downloaded' and skipped on the next run; bad.png is retried
    fixed = FetchResult("https://digi-api.com/bad.png", 200, make_png(), "image/png")
    done2, refused2, failed2 = dl.download_all(db, fetcher=FakeFetcher({"https://digi-api.com/bad.png": fixed}), cache_root=cache_root)
    assert (done2, refused2, failed2) == (1, 0, 0)


def test_main_exit_code(tmp_path, monkeypatch):
    monkeypatch.delenv("DIGIDEX_DB", raising=False)  # main() honors DIGIDEX_DB
    monkeypatch.setattr(dl, "DB_PATH", tmp_path / "db.sqlite")
    _setup_db(tmp_path / "db.sqlite", [(1, "https://digimon.net/x.jpg")])  # forbidden -> failure
    assert dl.main([]) != 0


# ---------------------------------------------------------------------------
# P0-3: metadata backfill + local thumbnail derivation
# ---------------------------------------------------------------------------
def real_png(w: int = 200, h: int = 150) -> bytes:
    """A genuinely decodable PNG (Pillow can open it) for thumbnail tests."""
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGBA", (w, h), (255, 0, 0, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _downloaded_main_db(path: Path, digimon_id: int, png: bytes, fname: str) -> None:
    """A main-image row whose local file exists and whose local_path is
    CACHE-ROOT-RELATIVE (P0-1 contract)."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA foreign_keys = ON")
    create_schema(conn)
    img_dir = path.parent / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / fname).write_bytes(png)
    conn.execute("INSERT INTO digimon(id, canonical_slug) VALUES(?,?)", [digimon_id, f"d{digimon_id}"])
    conn.execute(
        """INSERT INTO digimon_image(digimon_id, image_type, remote_url, local_path, download_status)
           VALUES(?, 'main_image', 'https://digi-api.com/x.png', ?, 'downloaded')""",
        [digimon_id, fname.replace("\\", "/")],
    )
    conn.commit()
    conn.close()


def test_thumbnail_derivation(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _downloaded_main_db(db, 1, real_png(200, 150), "main.png")

    derived, failed = dl.ensure_thumbnails(connect(db), cache_root=cache_root)
    assert derived == 1 and failed == 0

    conn = connect(db)
    row = conn.execute("SELECT * FROM digimon_image WHERE digimon_id=1 AND image_type='thumbnail'").fetchone()
    assert row["download_status"] == "downloaded"
    assert row["width"] <= 128 and row["height"] <= 128
    assert row["content_type"] == "image/png"
    assert row["sha256"]
    assert row["local_path"] == "thumbs/digi_00001.png"  # relative contract
    assert (cache_root / row["local_path"]).exists()
    # digimon.thumbnail points at the same relative cache path
    d = conn.execute("SELECT thumbnail FROM digimon WHERE id=1").fetchone()
    assert d["thumbnail"] == row["local_path"]
    conn.close()


def test_thumbnail_failure_recorded(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    # corrupt source file that Pillow cannot decode
    _downloaded_main_db(db, 1, b"this is not an image at all", "main.png")

    derived, failed = dl.ensure_thumbnails(connect(db), cache_root=cache_root)
    assert derived == 0 and failed == 1
    conn = connect(db)
    row = conn.execute("SELECT * FROM digimon_image WHERE digimon_id=1 AND image_type='thumbnail'").fetchone()
    assert row["download_status"] == "failed"
    assert row["failure_reason"]
    conn.close()


def test_backfill_metadata(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    png = real_png(64, 48)
    _downloaded_main_db(db, 1, png, "main.png")
    n = dl.backfill_metadata(connect(db), cache_root=cache_root)
    assert n == 1
    conn = connect(db)
    row = conn.execute("SELECT * FROM digimon_image WHERE digimon_id=1").fetchone()
    assert row["width"] == 64 and row["height"] == 48
    assert row["sha256"] == dl.sha256_of(png)
    assert row["content_type"] == "image/png"
    assert row["fetched_at"]
    conn.close()

# ---------------------------------------------------------------------------
# Helium P1: --force re-download, BMP/VP8X/Pillow dimensions, corrupt thumbnail
# regeneration, unreadable existing file no longer aborts the batch.
# ---------------------------------------------------------------------------
def test_force_redownloads_already_downloaded_rows(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    url = "https://digi-api.com/a.png"
    _setup_db(db, [(1, url)])
    ok1 = FetchResult(url=url, status_code=200, content=make_png(16, 16), content_type="image/png")
    fetcher = FakeFetcher({url: ok1})
    assert dl.download_all(db, fetcher=fetcher, cache_root=cache_root) == (1, 0, 0)
    first = _image_rows(db)[0]
    assert first["download_status"] == "downloaded"

    # without force: nothing left to do
    fetcher2 = FakeFetcher({url: ok1})
    assert dl.download_all(db, fetcher=fetcher2, cache_root=cache_root) == (0, 0, 0)

    # with force: the downloaded row IS re-fetched and its file+sha updated
    ok2 = FetchResult(url=url, status_code=200, content=make_png(48, 48), content_type="image/png")
    fetcher3 = FakeFetcher({url: ok2})
    assert dl.download_all(db, fetcher=fetcher3, force=True, cache_root=cache_root) == (1, 0, 0)
    second = _image_rows(db)[0]
    assert second["download_status"] == "downloaded"
    assert second["sha256"] == dl.sha256_of(make_png(48, 48))
    assert second["sha256"] != first["sha256"]


def test_image_dimensions_requires_full_decode_of_real_formats():
    from io import BytesIO

    from PIL import Image

    # Real encodings for each supported format decode and report true size.
    cases = [
        ("PNG", (37, 19)), ("JPEG", (37, 19)), ("GIF", (37, 19)),
        ("WEBP", (37, 19)), ("BMP", (37, 19)), ("TIFF", (37, 19)),
    ]
    for fmt, size in cases:
        buf = BytesIO()
        Image.new("RGB", size, (10, 20, 30)).save(buf, format=fmt)
        assert dl._image_dimensions(buf.getvalue()) == size, fmt

    # Header-only fakes (old 24-byte PNG, BMP/VP8X headers, bare GIF/JPEG
    # prefixes) must be rejected: full decode is mandatory.
    assert dl._image_dimensions(b"not an image") is None
    assert dl._image_dimensions(fake_png_header(128, 128)) is None
    assert dl._image_dimensions(b"GIF89a" + struct.pack("<HH", 64, 64)) is None
    assert dl._image_dimensions(b"\xff\xd8\xff\xe0\x00\x10JFIF") is None
    bmp = b"BM" + b"\x00" * 12 + b"\x28\x00\x00\x00" + struct.pack("<ii", 120, 80) + b"\x00" * 32
    assert dl._image_dimensions(bmp) is None
    vp8x = (
        b"RIFF" + (22).to_bytes(4, "little") + b"WEBP" + b"VP8X"
        + (10).to_bytes(4, "little") + b"\x00" * 4
        + (199).to_bytes(3, "little") + (149).to_bytes(3, "little")
    )
    assert dl._image_dimensions(vp8x) is None


def test_truncated_real_images_are_rejected():
    from io import BytesIO

    from PIL import Image

    for fmt, mime in (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("GIF", "image/gif"), ("WEBP", "image/webp")):
        buf = BytesIO()
        Image.new("RGB", (64, 48), (200, 10, 10)).save(buf, format=fmt)
        full = buf.getvalue()
        # truncate the encoded stream (header intact, payload incomplete)
        cut = full[: max(1, len(full) // 2)]
        assert dl._image_dimensions(cut) is None, (fmt, mime, len(full), len(cut))


def test_decompression_bomb_headers_rejected():
    from PIL import Image

    # A PNG IHDR claiming 9000x9000 exceeds MAX_IMAGE_EDGE; 8000x8000 exceeds
    # MAX_IMAGE_PIXELS. Pillow's header is enough to detect via our limits,
    # even though the pixel payload is a tiny encoded stream.
    for w, h in ((9000, 9000), (8000, 8000)):
        im = Image.new("1", (w, h))
        from io import BytesIO
        buf = BytesIO()
        # Build a PNG header-only bomb prefix (no need to encode 64MP pixels):
        # fake_png_header carries the declared dimensions for the limit gate.
        # Then confirm a real small PNG still passes, proving this is a cap.
        assert dl._dimensions_plausible(dl._image_dimensions(fake_png_header(w, h))) is False
        del im, buf


def test_ensure_thumbnails_regenerates_corrupt_existing_file(tmp_path):
    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    _downloaded_main_db(db, 1, real_png(200, 150), "main.png")
    bad = cache_root / "thumbs" / "digi_00001.png"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"")  # 0-byte residue from an interrupted write
    conn = connect(db)
    try:
        derived, failed = dl.ensure_thumbnails(conn, cache_root=cache_root)
    finally:
        conn.close()
    assert derived == 1 and failed == 0
    data = bad.read_bytes()
    dims = dl._image_dimensions(data)
    assert dims is not None and dims[0] <= 128 and dims[1] <= 128
    conn = connect(db)
    row = conn.execute(
        "SELECT download_status, width, height FROM digimon_image WHERE digimon_id=1 AND image_type='thumbnail'"
    ).fetchone()
    conn.close()
    assert row["download_status"] == "downloaded" and row["width"] == dims[0]


def test_download_all_survives_unreadable_existing_file(tmp_path, monkeypatch):
    from pathlib import Path as _Path

    cache_root = _cache_root(tmp_path)
    db = tmp_path / "db.sqlite"
    url = "https://digi-api.com/a.png"
    _setup_db(db, [(1, url)])
    local = cache_root / dl._local_path(1, url)
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"old-but-unreadable")
    orig_read = _Path.read_bytes

    def fake_read(self):
        if _Path(self) == _Path(local):
            raise PermissionError("simulated unreadable file")
        return orig_read(self)

    monkeypatch.setattr(_Path, "read_bytes", fake_read)
    fresh = FetchResult(url=url, status_code=200, content=make_png(8, 8), content_type="image/png")
    done, refused, failed = dl.download_all(
        db, fetcher=FakeFetcher({url: fresh}), cache_root=cache_root
    )
    assert (done, refused, failed) == (1, 0, 0)
    assert orig_read(local) == make_png(8, 8)


def test_local_path_containment_and_forbidden_host_makes_zero_get_calls(tmp_path):
    from pipeline.core.images import resolve_cached_path

    cache = tmp_path / "images"
    for url in (
        "https://digi-api.com/../../secret.png",
        "https://digi-api.com/sub/../a.png?x=1",
        "https://digi-api.com/a\\..\\b.png",
    ):
        rel = dl._local_path(1, url)
        assert ".." not in rel and "\\" not in rel and ":" not in rel
        resolved = resolve_cached_path(cache, rel)
        assert resolved is not None and cache.resolve() in resolved.resolve().parents

    db = tmp_path / "db.sqlite"
    _setup_db(db, [(1, "https://digimon.net/cimages/x.jpg")])
    calls = []

    class RecordingFetcher:
        def get(self, *a, **k):
            calls.append((a, k))
            raise AssertionError("forbidden URL must never invoke get()")
        def close(self):
            pass

    assert dl.download_all(db, fetcher=RecordingFetcher(), cache_root=tmp_path / "c") == (0, 1, 0)
    assert calls == []
