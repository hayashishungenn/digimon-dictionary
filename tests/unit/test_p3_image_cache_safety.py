"""P3 image cache/request safety regressions (synthetic Pillow bytes only)."""
from __future__ import annotations

import os
import sqlite3
from io import BytesIO
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

import scripts.download_images as dl
from pipeline.core.request import FetchResult
from pipeline.core.schema import create_schema


def _bytes(fmt: str = "PNG", size=(12, 12), color=(255, 0, 0)):
    b = BytesIO()
    Image.new("RGB", size, color).save(b, format=fmt)
    return b.getvalue()


def _setup_db(db: Path):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=DELETE")
    create_schema(c)
    c.execute("INSERT INTO digimon(id, canonical_slug) VALUES(1,'d1')")
    c.execute(
        "INSERT INTO digimon_image(digimon_id,image_type,remote_url,download_status) "
        "VALUES(1,'main_image','https://digi-api.com/a.png','pending')"
    )
    c.execute(
        "CREATE TRIGGER fail_upd BEFORE UPDATE ON digimon_image "
        "WHEN NEW.download_status='downloaded' AND OLD.sha256 IS NULL "
        "BEGIN SELECT RAISE(ABORT,'simulated db failure'); END"
    )
    c.commit()
    c.close()


def test_p0_3_db_rollback_failure_never_deletes_only_old_image(tmp_path):
    """P0-3: DB commit failure + new-file unlink failure must preserve old_path."""
    db = tmp_path / "db.sqlite"
    _setup_db(db)
    cache = tmp_path / "images"
    url = "https://digi-api.com/a.png"
    local = cache / dl._local_path(1, url)
    local.parent.mkdir(parents=True)
    old_bytes = _bytes("PNG", (12, 12), (255, 0, 0))
    new_bytes = _bytes("PNG", (12, 12), (0, 255, 0))
    local.write_bytes(old_bytes)

    class Fetcher:
        def get(self, *a, **k):
            return FetchResult(url, 200, new_bytes, "image/png")

        def close(self):
            pass

    real_unlink = Path.unlink

    def fail_unlink_new(self, *a, **k):
        if self == local:
            raise OSError("simulated unlink failure on new file")
        return real_unlink(self, *a, **k)

    with mock.patch.object(Path, "unlink", fail_unlink_new):
        done, refused, failed = dl.download_all(
            db, fetcher=Fetcher(), force=True, cache_root=cache
        )
    assert (done, refused, failed) == (0, 0, 1)
    # The only old backup must still exist somewhere (old_path or restored local)
    old_leftovers = list(cache.glob("*.old"))
    local_is_old = local.exists() and local.read_bytes() == old_bytes
    assert local_is_old or any(p.read_bytes() == old_bytes for p in old_leftovers), (
        "P0-3: original image bytes were lost"
    )


def test_multiframe_per_frame_and_cumulative_pixel_caps(monkeypatch):
    # three-frame GIF 16x16 = 256 pixels/frame, 768 total
    frames = [Image.new("RGB", (16, 16), (i * 70, 0, 0)) for i in range(3)]
    b = BytesIO()
    frames[0].save(b, format="GIF", save_all=True, append_images=frames[1:], duration=10, loop=0)
    gif = b.getvalue()
    monkeypatch.setattr(dl, "MAX_TOTAL_FRAME_PIXELS", 512)
    assert dl._image_dimensions(gif) is None  # 3 * 256 = 768 > 512
    monkeypatch.setattr(dl, "MAX_TOTAL_FRAME_PIXELS", 768)
    assert dl._image_dimensions(gif) == (16, 16)  # exact boundary accepted
    monkeypatch.setattr(dl, "MAX_TOTAL_FRAME_PIXELS", 256)
    # single frame 256 still passes at cap 256
    one = BytesIO()
    Image.new("RGB", (16, 16)).save(one, format="GIF")
    assert dl._image_dimensions(one.getvalue()) == (16, 16)

    # multi-frame TIFF: frame 0 tiny, frame 1 exceeds MAX_IMAGE_EDGE
    tif = BytesIO()
    Image.new("1", (4, 4), 0).save(
        tif, format="TIFF", save_all=True,
        append_images=[Image.new("1", (9000, 16), 0)], compression="tiff_lzw",
    )
    assert dl._image_dimensions(tif.getvalue()) is None

    # APNG multi-frame is fully decoded too
    apng = BytesIO()
    frames[0].save(apng, format="PNG", save_all=True, append_images=frames[1:], duration=10, loop=0)
    monkeypatch.setattr(dl, "MAX_TOTAL_FRAME_PIXELS", 64_000_000)
    assert dl._image_dimensions(apng.getvalue()) == (16, 16)


def test_environment_errors_are_not_misclassified_as_corrupt_cache(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite"
    _setup_db(db)
    cache = tmp_path / "images"
    png = _bytes("PNG", (16, 16))
    local = cache / "main.png"
    local.parent.mkdir(parents=True)
    local.write_bytes(png)
    c = sqlite3.connect(db)
    c.execute("DROP TRIGGER fail_upd")
    c.execute(
        "UPDATE digimon_image SET local_path='main.png', download_status='downloaded', sha256=? WHERE id=1",
        [dl.sha256_of(png)],
    )
    c.commit()
    c.close()
    import PIL.Image as PILImage

    monkeypatch.setattr(PILImage, "open", lambda *a, **k: (_ for _ in ()).throw(MemoryError("oom")))
    with pytest.raises(dl.ImageEnvironmentError):
        dl._image_dimensions(png)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(dl.ImageEnvironmentError):
            dl.backfill_metadata(conn, cache_root=cache)
        row = conn.execute("SELECT download_status, sha256 FROM digimon_image WHERE id=1").fetchone()
        assert row["download_status"] == "downloaded"
        assert row["sha256"] == dl.sha256_of(png)
    finally:
        conn.close()


def test_missing_main_and_thumbnail_failure_clear_stale_thumbnail(tmp_path):
    db = tmp_path / "db.sqlite"
    _setup_db(db)
    cache = tmp_path / "images"
    cache.mkdir(parents=True)
    png = _bytes("PNG", (80, 60))
    main = cache / "main.png"
    main.write_bytes(png)
    thumb = cache / "thumbs" / "digi_00001.png"
    thumb.parent.mkdir(parents=True)
    thumb.write_bytes(png)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("DROP TRIGGER fail_upd")
    conn.execute("UPDATE digimon_image SET local_path='main.png', download_status='downloaded' WHERE id=1")
    conn.execute(
        "INSERT INTO digimon_image(digimon_id,image_type,local_path,download_status) "
        "VALUES(1,'thumbnail','thumbs/digi_00001.png','downloaded')"
    )
    conn.execute("UPDATE digimon SET thumbnail='thumbs/digi_00001.png' WHERE id=1")
    conn.commit()
    # first derive succeeds and writes manifest
    assert dl.ensure_thumbnails(conn, cache_root=cache) == (1, 0)
    # now remove main: thumbnail regeneration must fail and clear stale ref/file
    main.unlink()
    derived, failed = dl.ensure_thumbnails(conn, cache_root=cache)
    assert derived == 0 and failed == 1
    d = conn.execute("SELECT thumbnail FROM digimon WHERE id=1").fetchone()
    assert d["thumbnail"] is None
    assert not thumb.exists()
    # backfill marks missing downloaded main as failed
    conn.execute("UPDATE digimon_image SET download_status='downloaded' WHERE id=1 AND image_type='main_image'")
    conn.commit()
    n = dl.backfill_metadata(conn, cache_root=cache)
    assert n == 0
    row = conn.execute("SELECT download_status FROM digimon_image WHERE id=1 AND image_type='main_image'").fetchone()
    assert row["download_status"] == "failed"
    conn.close()


def test_cache_hit_rejects_symlink_oversize_and_implausible_before_read(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite"
    _setup_db(db)
    cache = tmp_path / "images"
    cache.mkdir(parents=True)
    url = "https://digi-api.com/a.png"
    local = cache / dl._local_path(1, url)
    # oversize cache file: rejected before trusting; fetch failure preserves file
    local.write_bytes(b"X" * 100)
    monkeypatch.setattr(dl, "MAX_IMAGE_BYTES", 50)
    class FailFetch:
        def __init__(self):
            self.called = 0
        def get(self, *a, **k):
            self.called += 1
            raise OSError("simulated network failure")
        def close(self): pass
    ff = FailFetch()
    assert dl.download_all(db, fetcher=ff, cache_root=cache) == (0, 0, 1)
    assert ff.called == 1
    assert local.read_bytes() == b"X" * 100
    monkeypatch.setattr(dl, "MAX_IMAGE_BYTES", 12 * 1024 * 1024)

    # symlink cache file pointing outside is never trusted
    outside = tmp_path / "outside.png"
    outside.write_bytes(_bytes("PNG", (16, 16)))
    local.unlink()
    try:
        os.symlink(outside, local)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation not permitted: {exc}")
    c = sqlite3.connect(db)
    c.execute("UPDATE digimon_image SET download_status='pending', sha256=NULL WHERE id=1")
    c.commit()
    c.close()
    ff2 = FailFetch()
    assert dl.download_all(db, fetcher=ff2, cache_root=cache) == (0, 0, 1)
    assert local.is_symlink()  # not replaced/deleted on fetch failure
    assert local.read_bytes() == outside.read_bytes()


def test_refused_row_commit_is_not_rolled_back_by_later_failure(tmp_path):
    db = tmp_path / "db.sqlite"
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=DELETE")
    create_schema(c)
    c.execute("INSERT INTO digimon(id, canonical_slug) VALUES(1,'d1')")
    c.execute("INSERT INTO digimon(id, canonical_slug) VALUES(2,'d2')")
    c.execute(
        "INSERT INTO digimon_image(digimon_id,image_type,remote_url,download_status) "
        "VALUES(1,'main_image','https://evil.test/x.png','pending')"
    )
    c.execute(
        "INSERT INTO digimon_image(digimon_id,image_type,remote_url,download_status) "
        "VALUES(2,'main_image','https://digi-api.com/a.png','pending')"
    )
    c.execute(
        "CREATE TRIGGER fail_second BEFORE UPDATE ON digimon_image "
        "WHEN NEW.download_status='downloaded' AND OLD.digimon_id=2 "
        "BEGIN SELECT RAISE(ABORT,'simulated failure'); END"
    )
    c.commit()
    c.close()
    cache = tmp_path / "images"
    url = "https://digi-api.com/a.png"
    class F:
        def get(self, *a, **k):
            return FetchResult(url, 200, _bytes("PNG", (12, 12)), "image/png")
        def close(self): pass
    done, refused, failed = dl.download_all(db, fetcher=F(), cache_root=cache)
    assert (done, refused, failed) == (0, 1, 1)
    c = sqlite3.connect(db)
    rows = {r[0]: r[1] for r in c.execute("SELECT digimon_id, download_status FROM digimon_image")}
    c.close()
    assert rows[1] == "failed"  # committed independently despite later rollback
    assert rows[2] == "failed"


def test_old_downloaded_row_unchanged_when_force_refresh_fails(tmp_path):
    db = tmp_path / "db.sqlite"
    _setup_db(db)
    cache = tmp_path / "images"
    url = "https://digi-api.com/a.png"
    local = cache / dl._local_path(1, url)
    local.parent.mkdir(parents=True)
    old = _bytes("PNG", (12, 12), (255, 0, 0))
    local.write_bytes(old)
    c = sqlite3.connect(db)
    c.execute("DROP TRIGGER fail_upd")
    c.execute(
        "UPDATE digimon_image SET local_path=?, download_status='downloaded', sha256=? WHERE id=1",
        [dl._local_path(1, url), dl.sha256_of(old)],
    )
    c.commit()
    c.close()
    class BadFetch:
        def get(self, *a, **k):
            return FetchResult(url, 200, b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png")
        def close(self): pass
    assert dl.download_all(db, fetcher=BadFetch(), force=True, cache_root=cache) == (0, 0, 1)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    row = c.execute("SELECT local_path, sha256, download_status FROM digimon_image WHERE id=1").fetchone()
    c.close()
    assert local.read_bytes() == old
    assert row["local_path"] == dl._local_path(1, url)
    assert row["sha256"] == dl.sha256_of(old)
    assert row["download_status"] == "downloaded"


def test_main_still_stamps_hash_after_stage_exception_and_fetcher_close(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite"
    _setup_db(db)
    import pipeline.core.manifest as manifest_mod

    real_download_all = dl.download_all
    monkeypatch.setenv("DIGIDEX_DB", str(db))
    monkeypatch.setattr(dl, "download_all", lambda *a, **k: (0, 0, 0))
    monkeypatch.setattr(dl, "backfill_metadata", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stage boom")))
    monkeypatch.setattr(dl, "ensure_thumbnails", lambda *a, **k: (0, 0))
    calls = {"stamp": 0}
    monkeypatch.setattr(manifest_mod, "stamp_db_hash", lambda *a, **k: calls.__setitem__("stamp", calls["stamp"] + 1))
    assert dl.main([]) == 1
    assert calls["stamp"] == 1

    # conn.close() raising must still close the internally created fetcher
    class BadConn:
        def execute(self, *a, **k):
            class Cur:
                def fetchall(self): return []
            return Cur()
        def commit(self): pass
        def rollback(self): pass
        def close(self): raise OSError("simulated close failure")
    class FF:
        def __init__(self): self.closed = False
        def get(self, *a, **k): raise AssertionError("no rows expected")
        def close(self): self.closed = True
    ff = FF()
    monkeypatch.setattr(dl, "connect", lambda *a, **k: BadConn())
    monkeypatch.setattr(dl, "Fetcher", lambda **k: ff)
    with pytest.raises(OSError, match="close failure"):
        real_download_all(db, cache_root=tmp_path / "c")
    assert ff.closed is True
