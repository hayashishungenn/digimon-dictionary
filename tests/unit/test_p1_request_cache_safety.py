"""P1 cache/redirect/retry/image-host safety tests (MockTransport, synthetic)."""
from __future__ import annotations

import json
import sqlite3
import struct

import httpx
import pytest

import pipeline.core.request as rq
import scripts.download_images as dl
from pipeline.core.request import Fetcher, _cache_key


def _png(w=8, h=8):
    """Genuinely decodable PNG (full decode required since P2)."""
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (w, h), (0, 0, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _fake_png_header(w=128, h=128):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", w, h)


def _fetcher(handler, *, cache_dir=None, max_retries=0):
    f = Fetcher(cache_dir=cache_dir, rate_per_second=1000, max_retries=max_retries)
    f._client.close()
    f._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return f


# ---------------------------------------------------------------------------
# cache validation + conditional refresh semantics
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_meta", [
    [], "not-an-object", 42,
    {}, {"url": "https://x", "status_code": 200},  # missing content_hex
    {"url": 123, "status_code": 200, "content_hex": "6f6b"},
    {"url": "https://x", "status_code": "200", "content_hex": "6f6b"},
    {"url": "https://x", "status_code": True, "content_hex": "6f6b"},
    {"url": "https://x", "status_code": 200, "content_hex": "zz-not-hex"},
    {"url": "https://x", "status_code": 200, "content_hex": 123},
    {"url": "https://x", "status_code": 200, "content_hex": "6f6b", "content_type": {"x": 1}},
    {"url": "https://x", "status_code": 200, "content_hex": "6f6b", "etag": 5},
])
def test_malformed_cache_metadata_is_safely_rejected(tmp_path, bad_meta):
    url = "https://example.test/x"
    cache = tmp_path / f"{_cache_key(url, None)}.cache"
    cache.write_text(json.dumps(bad_meta), "utf-8")
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(200, content=b"fresh", headers={"content-type": "text/plain"})

    f = _fetcher(handler, cache_dir=tmp_path)
    try:
        r = f.get(url)
        assert r.content == b"fresh" and r.from_cache is False
        assert calls["n"] == 1
        # the malformed entry is replaced by a valid cache record
        assert json.loads(cache.read_text("utf-8"))["content_hex"] == b"fresh".hex()
    finally:
        f.close()


def test_conditional_refresh_200_updates_cache_and_304_keeps_it(tmp_path, monkeypatch):
    monkeypatch.setattr(rq, "_sleep", lambda s: None)
    url = "https://example.test/x"
    state = {"mode": "v1"}

    def handler(req):
        if state["mode"] == "v1":
            return httpx.Response(200, content=b"v1", headers={"etag": '"e1"'})
        if state["mode"] == "fail":
            return httpx.Response(500, content=b"")
        if state["mode"] == "v2":
            return httpx.Response(200, content=b"v2", headers={"etag": '"e2"'})
        if state["mode"] == "304":
            assert req.headers.get("if-none-match") == '"e2"'
            return httpx.Response(304, content=b"")
        raise AssertionError(state["mode"])

    f = _fetcher(handler, cache_dir=tmp_path, max_retries=1)
    try:
        assert f.get(url).content == b"v1"
        # failed refresh (500) must never overwrite the valid cached copy
        state["mode"] = "fail"
        with pytest.raises(httpx.HTTPError):
            f.get(url, use_cache=False)
        cache_file = tmp_path / f"{_cache_key(url, None)}.cache"
        assert bytes.fromhex(json.loads(cache_file.read_text("utf-8"))["content_hex"]) == b"v1"
        # 200 on conditional refresh replaces cache
        state["mode"] = "v2"
        r2 = f.get(url, use_cache=False)
        assert r2.content == b"v2" and r2.from_cache is False
        assert bytes.fromhex(json.loads(cache_file.read_text("utf-8"))["content_hex"]) == b"v2"
        # subsequent cache-hit read returns the updated copy
        r3 = f.get(url)
        assert r3.from_cache is True and r3.content == b"v2"
        # 304 keeps the validated cached copy untouched
        state["mode"] = "304"
        before = cache_file.read_bytes()
        r4 = f.get(url, use_cache=False)
        assert r4.from_cache is True and r4.content == b"v2"
        assert cache_file.read_bytes() == before
    finally:
        f.close()


def test_retry_rules_fast_fail_403_and_limit_429(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(rq, "_sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def forbidden(req):
        calls["n"] += 1
        return httpx.Response(403, content=b"no")

    f = _fetcher(forbidden, cache_dir=tmp_path, max_retries=3)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            f.get("https://example.test/forbidden")
        assert calls["n"] == 1  # non-transient 4xx: no retries, no sleeps
        assert sleeps == []
    finally:
        f.close()

    calls["n"] = 0
    sleeps.clear()

    def too_many(req):
        calls["n"] += 1
        return httpx.Response(429, content=b"", headers={"retry-after": "1"})

    f2 = _fetcher(too_many, cache_dir=tmp_path, max_retries=2)
    try:
        with pytest.raises(httpx.HTTPError):
            f2.get("https://example.test/429")
        assert calls["n"] == 3  # initial + 2 retries, then stop
        assert len(sleeps) == 2
    finally:
        f2.close()


# ---------------------------------------------------------------------------
# per-hop redirect validation + private target rejection + byte cap
# ---------------------------------------------------------------------------
def test_redirect_to_unapproved_host_is_refused_before_request(tmp_path):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        if str(req.url).startswith("https://a.test/"):
            return httpx.Response(302, headers={"location": "https://evil.test/x"})
        return httpx.Response(200, content=b"ok")

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="not in the allowed host"):
            f.get("https://a.test/start", allowed_hosts={"a.test"})
        assert seen == ["https://a.test/start"]  # evil.test was never requested
    finally:
        f.close()


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.5/x",
    "http://169.254.169.254/latest", "http://[::1]/x", "file:///etc/passwd",
])
def test_private_or_non_http_targets_refused_before_any_request(tmp_path, target):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, content=b"ok")

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError):
            f.get(target)
        assert seen == []
    finally:
        f.close()


def test_allowed_redirect_chain_and_hop_limit(tmp_path):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        p = req.url.path
        if p == "/start":
            return httpx.Response(302, headers={"location": "/next"})  # relative
        if p == "/next":
            return httpx.Response(307, headers={"location": "https://b.test/final"})
        if p == "/loop":
            return httpx.Response(302, headers={"location": "/loop"})
        return httpx.Response(200, content=b"done")

    f = _fetcher(handler, cache_dir=None)
    try:
        r = f.get("https://a.test/start", allowed_hosts={"a.test", "b.test"})
        assert r.content == b"done"
        assert seen == ["https://a.test/start", "https://a.test/next", "https://b.test/final"]
        seen.clear()
        with pytest.raises(httpx.HTTPError, match="too many redirects"):
            f.get("https://a.test/loop", allowed_hosts={"a.test"}, max_redirects=2)
        assert len(seen) == 3  # start + 2 allowed hops, then refuse
    finally:
        f.close()


def test_redirect_to_other_allowed_host_but_private_or_wrong_scheme_rejected(tmp_path):
    seen: list[str] = []

    def handler(req):
        seen.append(str(req.url))
        if req.url.path == "/to-file":
            return httpx.Response(302, headers={"location": "file:///etc/passwd"})
        if req.url.path == "/to-private":
            return httpx.Response(302, headers={"location": "http://192.168.1.1/x"})
        if req.url.path == "/to-localhost":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/x"})
        return httpx.Response(200, content=b"ok")

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="non-http"):
            f.get("https://a.test/to-file", allowed_hosts={"a.test"})
        assert seen == ["https://a.test/to-file"]
        seen.clear()
        # Explicitly include the private target in the allow-list (simulated
        # only; MockTransport never connects): private-IP refusal must still
        # win, with exactly one initial request and no hop to the target.
        with pytest.raises(httpx.HTTPError, match="private/loopback"):
            f.get("https://a.test/to-private",
                  allowed_hosts={"a.test", "192.168.1.1"})
        assert seen == ["https://a.test/to-private"]
        seen.clear()
        with pytest.raises(httpx.HTTPError, match="private/loopback"):
            f.get("https://a.test/to-localhost",
                  allowed_hosts={"a.test", "127.0.0.1"})
        assert seen == ["https://a.test/to-localhost"]
    finally:
        f.close()


def test_max_bytes_rejects_oversized_response_and_cache(tmp_path):
    def big_header(req):
        return httpx.Response(200, content=b"x", headers={"content-length": "999999"})

    f = _fetcher(big_header, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="Content-Length"):
            f.get("https://a.test/big", max_bytes=100)
    finally:
        f.close()

    def big_body(req):
        return httpx.Response(200, content=b"x" * 200)

    f2 = _fetcher(big_body, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="exceeds limit"):
            f2.get("https://a.test/big", max_bytes=100)
    finally:
        f2.close()


def test_cached_response_byte_cap_rejects_without_network(tmp_path):
    url = "https://example.test/cached-big"
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=b"z" * 200, headers={"etag": '"big"'})
        return httpx.Response(200, content=b"s" * 50, headers={"etag": '"small"'})

    f = _fetcher(handler, cache_dir=tmp_path)
    try:
        r = f.get(url)
        assert len(r.content) == 200 and calls["n"] == 1
        # Cache hit larger than max_bytes must be rejected, not served and not
        # silently bypassed to the network.
        with pytest.raises(httpx.HTTPError, match="cached response.*exceeds limit"):
            f.get(url, max_bytes=100)
        assert calls["n"] == 1
        # An explicit refresh must not leak/serve the oversized cached copy;
        # it replaces the cache with a fresh response that fits the cap.
        r2 = f.get(url, use_cache=False, max_bytes=100)
        assert r2.from_cache is False and len(r2.content) == 50
        assert calls["n"] == 2
    finally:
        f.close()


def test_chunked_oversized_response_without_content_length_rejected_and_closed():
    state = {"closed": False, "response": None}

    def chunks():
        try:
            for _ in range(5):
                yield b"x" * 50
        finally:
            state["closed"] = True

    def handler(req):
        resp = httpx.Response(200, content=chunks(), headers={})
        state["response"] = resp
        return resp

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="exceeds limit"):
            f.get("https://a.test/chunked", max_bytes=100)
    finally:
        f.close()
    resp = state["response"]
    assert resp is not None
    assert "content-length" not in {k.lower() for k in resp.headers}
    assert "chunked" in (resp.headers.get("transfer-encoding") or "").lower()
    assert resp.is_closed is True
    assert state["closed"] is True


# ---------------------------------------------------------------------------
# download_images: per-hop allowlist + bytes/dimension gates (MockTransport)
# ---------------------------------------------------------------------------
def _img_db(path, url):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    create_schema = __import__("pipeline.core.schema", fromlist=["create_schema"]).create_schema
    create_schema(conn)
    conn.execute("INSERT INTO digimon(id, canonical_slug) VALUES(1,'agumon')")
    conn.execute(
        "INSERT INTO digimon_image(digimon_id, image_type, remote_url, download_status) VALUES(1,'main_image',?,'pending')",
        [url],
    )
    conn.commit()
    conn.close()


def _img_rows(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM digimon_image").fetchall()
    finally:
        conn.close()


def test_download_all_refuses_unapproved_redirect_hop_and_private_urls(tmp_path):
    url = "https://digi-api.com/a.png"
    db = tmp_path / "db.sqlite"
    _img_db(db, url)
    cache = tmp_path / "images"
    seen = []

    def handler(req):
        seen.append(str(req.url))
        if str(req.url).startswith("https://digi-api.com/"):
            return httpx.Response(302, headers={"location": "https://evil.test/x.png"})
        return httpx.Response(200, content=_png(), headers={"content-type": "image/png"})

    f = _fetcher(handler, cache_dir=None)
    try:
        done, refused, failed = dl.download_all(db, fetcher=f, cache_root=cache)
    finally:
        f.close()
    assert (done, refused, failed) == (0, 0, 1)
    assert seen == [url]  # disallowed redirect target never fetched
    assert _img_rows(db)[0]["download_status"] == "failed"

    # initial URL checks: evil host / private IP / file scheme refused without I/O
    for bad_url in ("https://evil.test/a.png", "http://127.0.0.1/a.png", "file:///etc/passwd"):
        db2 = tmp_path / f"bad{abs(hash(bad_url))}.sqlite"
        _img_db(db2, bad_url)
        calls = []

        class RecordingFetcher:
            def get(self, *a, _calls=calls, **k):
                _calls.append(a)
                raise AssertionError("must not be called")

        done, refused, failed = dl.download_all(db2, fetcher=RecordingFetcher(), cache_root=tmp_path / "c2")
        assert refused == 1 and calls == []


def test_download_all_allows_redirect_between_approved_hosts_and_caps_size(tmp_path, monkeypatch):
    url = "https://digi-api.com/a.png"
    db = tmp_path / "db.sqlite"
    _img_db(db, url)
    cache = tmp_path / "images"

    def handler(req):
        if str(req.url).startswith("https://digi-api.com/"):
            return httpx.Response(302, headers={"location": "https://wikimon.net/a.png"})
        assert str(req.url) == "https://wikimon.net/a.png"
        return httpx.Response(200, content=_png(16, 16), headers={"content-type": "image/png"})

    f = _fetcher(handler, cache_dir=None)
    try:
        done, refused, failed = dl.download_all(db, fetcher=f, cache_root=cache)
    finally:
        f.close()
    assert (done, refused, failed) == (1, 0, 0)
    assert _img_rows(db)[0]["download_status"] == "downloaded"

    # byte cap gate (constant lowered for the synthetic tiny image)
    db2 = tmp_path / "db2.sqlite"
    _img_db(db2, url)
    monkeypatch.setattr(dl, "MAX_IMAGE_BYTES", 10)

    def tiny_cap(req):
        return httpx.Response(200, content=_png(), headers={"content-type": "image/png"})

    f2 = _fetcher(tiny_cap, cache_dir=None)
    try:
        done, refused, failed = dl.download_all(db2, fetcher=f2, cache_root=tmp_path / "c2")
    finally:
        f2.close()
    assert failed == 1 and done == 0


# ---------------------------------------------------------------------------
# store._ensure_type: ignored INSERT must not reuse a stale lastrowid
# ---------------------------------------------------------------------------
def test_ensure_type_reselects_id_after_ignored_insert(tmp_path):
    from pipeline.merge.store import CanonicalStore

    conn = sqlite3.connect(tmp_path / "types.sqlite")
    conn.row_factory = sqlite3.Row
    create_schema = __import__("pipeline.core.schema", fromlist=["create_schema"]).create_schema
    create_schema(conn)
    store = CanonicalStore(conn)
    id_b = store._ensure_type("B")  # establishes a non-zero lastrowid on the conn
    conn.execute("INSERT INTO type(name) VALUES('A')")
    conn.commit()
    id_a = conn.execute("SELECT id FROM type WHERE name='A'").fetchone()["id"]
    assert id_a != id_b
    # establish a stale lastrowid different from the target id
    conn.execute("INSERT INTO type(name) VALUES('C')")
    conn.commit()
    stale_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    assert stale_id != id_a

    class RaceConn:
        """Simulates a missed SELECT right before INSERT OR IGNORE is ignored."""

        def __init__(self, real):
            self._real = real
            self._missed = False
            self.insert_rowcount = None
            self.insert_lastrowid = None

        def execute(self, sql, *args, **kwargs):
            target = None
            if args:
                first = args[0]
                target = first[0] if isinstance(first, (list, tuple)) and first else first
            if "SELECT id FROM type WHERE name" in str(sql) and target == "A" and not self._missed:
                self._missed = True
                return _EmptyCursor()
            cur = self._real.execute(sql, *args, **kwargs)
            if "INSERT OR IGNORE INTO type" in str(sql):
                self.insert_rowcount = cur.rowcount
                self.insert_lastrowid = cur.lastrowid
            return cur

    class _EmptyCursor:
        def fetchone(self):
            return None

    race_conn = RaceConn(conn)
    raced = CanonicalStore(race_conn, run_id="r1")
    assert raced._ensure_type("A") == id_a  # not the stale lastrowid == id_b
    # Explicit proof the race path fired and the stale id differs from target.
    assert race_conn._missed is True
    assert id_a != id_b
    # the ignored INSERT actually happened: rowcount 0 and lastrowid is stale
    assert race_conn.insert_rowcount == 0
    assert race_conn.insert_lastrowid == stale_id != id_a
    conn.close()


def test_304_never_returns_oversized_cached_copy(tmp_path):
    url = "https://example.test/big-304"
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=b"B" * 200, headers={"etag": '"big"'})
        return httpx.Response(304, headers={"etag": '"big"'})

    f = _fetcher(handler, cache_dir=tmp_path)
    try:
        assert len(f.get(url).content) == 200
        with pytest.raises(httpx.HTTPError, match="exceeds limit|without a valid cached"):
            f.get(url, use_cache=False, max_bytes=100)
        # cache hit path also rejects
        with pytest.raises(httpx.HTTPError, match="cached response.*exceeds limit"):
            f.get(url, max_bytes=100)
    finally:
        f.close()


def test_chunked_cap_consumes_bounded_chunks_and_closes_stream():
    state = {"yielded": 0, "closed": False, "resp": None}

    def chunks():
        try:
            for _ in range(100):
                state["yielded"] += 1
                yield b"z" * 64
        finally:
            state["closed"] = True

    def handler(req):
        r = httpx.Response(200, content=chunks(), headers={})
        state["resp"] = r
        return r

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="exceeds limit"):
            f.get("https://a.test/chunked2", max_bytes=200)
    finally:
        f.close()
    assert state["yielded"] <= 4
    assert state["closed"] is True
    assert state["resp"].is_closed is True


def test_oversized_cached_image_no_residue_and_old_valid_file_unchanged(tmp_path, monkeypatch):
    import sqlite3
    from io import BytesIO

    from PIL import Image

    from tests.unit.test_p3_image_cache_safety import _setup_db

    db = tmp_path / "db.sqlite"
    _setup_db(db)
    c = sqlite3.connect(db)
    c.execute("DROP TRIGGER fail_upd")
    c.commit()
    c.close()
    cache = tmp_path / "images"
    url = "https://digi-api.com/a.png"
    local = cache / dl._local_path(1, url)
    local.parent.mkdir(parents=True)
    buf = BytesIO()
    Image.new("RGB", (12, 12), (255, 0, 0)).save(buf, format="PNG")
    old = buf.getvalue()
    local.write_bytes(old)
    monkeypatch.setattr(dl, "MAX_IMAGE_BYTES", max(1, len(old) - 1))
    # cached file is too large for the configured cap -> not trusted; fetch fails
    class Fail:
        def get(self, *a, **k):
            raise OSError("network down")
        def close(self): pass
    assert dl.download_all(db, fetcher=Fail(), cache_root=cache) == (0, 0, 1)
    assert local.read_bytes() == old
    assert not list(cache.rglob("*.tmp")) and not list(cache.rglob("*.old"))
