"""Fetcher cache behavior (P5): per-host buckets, Retry-After, conditional
revalidation, atomic cache writes. Hermetic: httpx MockTransport, no network.
"""
from __future__ import annotations

import json

import httpx

from pipeline.core.request import Fetcher


class _Resp:
    def __init__(self, status_code=200, body=b"ok", headers=None):
        self.status_code = status_code
        self.content = body
        self.headers = headers or {}
        self.url = "https://example.test/x"
        self.http_version = "HTTP/1.1"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "https://example.test/x"), response=None)


def _fetcher(handler, tmp_path, **kw):
    f = Fetcher(cache_dir=tmp_path, rate_per_second=1000, **kw)
    seen: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request, len(seen))

    f._client = httpx.Client(transport=httpx.MockTransport(transport), follow_redirects=True)
    f.seen = seen  # type: ignore[attr-defined]
    return f


def test_cache_hit_skips_network_and_keeps_validators(tmp_path):
    def handler(req, n):
        return httpx.Response(200, content=b"hello", headers={"ETag": '"v1"', "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT", "Content-Type": "text/plain"})

    f = _fetcher(handler, tmp_path)
    r1 = f.get("https://example.test/x")
    assert r1.content == b"hello" and r1.etag == '"v1"'
    r2 = f.get("https://example.test/x")
    assert r2.from_cache is True and r2.content == b"hello"
    assert len(f.seen) == 1


def test_conditional_revalidation_304_serves_cache(tmp_path):
    """use_cache=False refresh sends validators and honors 304 by serving the
    cached body. (The force=True full-bypass path is covered separately in
    test_adapters.py::test_fetcher_force_bypasses_cache — force must never
    send validators, it replaces the cache entry with the fresh body.)"""
    calls = {"n": 0}

    def handler(req, n):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, content=b"hello", headers={"ETag": '"v1"'})
        assert req.headers.get("if-none-match") == '"v1"'
        return httpx.Response(304, content=b"")

    f = _fetcher(handler, tmp_path)
    assert f.get("https://example.test/x").content == b"hello"
    r = f.get("https://example.test/x", use_cache=False)
    assert r.content == b"hello" and r.status_code == 200
    assert r.from_cache is True


def test_retry_after_seconds_capped(tmp_path):
    def handler(req, n):
        if n == 1:
            return httpx.Response(429, content=b"", headers={"Retry-After": "9999"})
        return httpx.Response(200, content=b"ok")

    class R:
        headers = {"retry-after": "9999"}
    assert Fetcher._retry_after_delay(R(), 0) == 120.0
    # full path: retries once (delay capped in practice via monkeypatch below)
    f = _fetcher(handler, tmp_path)
    import pipeline.core.request as rq
    orig_sleep = rq.time.sleep
    sleeps: list[float] = []
    rq.time.sleep = lambda s: sleeps.append(s)  # type: ignore[misc]
    try:
        r = f.get("https://example.test/x")
    finally:
        rq.time.sleep = orig_sleep  # type: ignore[misc]
    assert r.content == b"ok"
    assert sleeps and sleeps[0] == 120.0


def test_per_host_buckets_independent(tmp_path):
    f = _fetcher(lambda req, n: httpx.Response(200, content=b"x"), tmp_path)
    a1 = f._bucket_for("https://a.test/1")
    a2 = f._bucket_for("https://a.test/2")
    b1 = f._bucket_for("https://b.test/1")
    assert a1 is a2 and a1 is not b1


def test_cache_write_is_atomic_no_tmp_left(tmp_path):
    f = _fetcher(lambda req, n: httpx.Response(200, content=b"data"), tmp_path)
    f.get("https://example.test/x")
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    cached = list(tmp_path.glob("*.cache"))
    assert len(cached) == 1
    meta = json.loads(cached[0].read_text("utf-8"))
    assert meta["content_hex"] == b"data".hex()
