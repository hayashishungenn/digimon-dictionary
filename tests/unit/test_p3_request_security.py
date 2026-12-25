"""P3 request cache identity, streaming caps, redirect auth and lifecycle tests."""
from __future__ import annotations

import gzip

import httpx
import pytest

from pipeline.core.request import Fetcher, _cache_key, _redact_url


def _fetcher(handler, *, cache_dir=None, max_retries=0, headers=None, force=False):
    f = Fetcher(cache_dir=cache_dir, rate_per_second=1000, max_retries=max_retries,
                headers=headers, force=force)
    f._client.close()
    f._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    return f


def test_cache_hit_enforces_current_allowed_hosts_and_final_url(tmp_path):
    url = "https://a.test/start"
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if req.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://b.test/final"})
        return httpx.Response(200, content=b"cached-body")

    f = _fetcher(handler, cache_dir=tmp_path)
    try:
        r = f.get(url, allowed_hosts={"a.test", "b.test"})
        assert r.content == b"cached-body" and calls["n"] == 2
        # cache hit must re-validate initial URL and final cached URL
        with pytest.raises(httpx.HTTPError, match="allowed host"):
            f.get(url, allowed_hosts={"a.test"})
        assert calls["n"] == 2  # no network for rejected cache hit
        with pytest.raises(httpx.HTTPError, match="allowed host"):
            f.get(url, allowed_hosts={"b.test"})
        assert calls["n"] == 2
    finally:
        f.close()


def test_cache_isolation_by_auth_identity_and_validators(tmp_path):
    url = "https://a.test/private"
    seen = {"alice": 0, "bob": 0}
    auth_seen = []

    def make_handler(who):
        def handler(req):
            seen[who] += 1
            auth_seen.append((who, req.headers.get("authorization")))
            if req.headers.get("if-none-match") == f'"{who}-v1"':
                return httpx.Response(304, headers={"etag": f'"{who}-v1"'})
            return httpx.Response(200, content=f"{who}-data".encode(),
                                  headers={"etag": f'"{who}-v1"'})
        return handler

    fa = _fetcher(make_handler("alice"), cache_dir=tmp_path,
                  headers={"Authorization": "Bearer alice-secret"})
    fb = _fetcher(make_handler("bob"), cache_dir=tmp_path,
                  headers={"Authorization": "Bearer bob-secret"})
    try:
        ra = fa.get(url)
        rb = fb.get(url)
        assert ra.content == b"alice-data"
        assert rb.content == b"bob-data"
        assert seen == {"alice": 1, "bob": 1}
        # separate cache files/keys; conditional refresh uses own validator
        assert _cache_key(url, None) != _cache_key(url, None, "x")
        fa2 = _fetcher(make_handler("alice"), cache_dir=tmp_path,
                       headers={"Authorization": "Bearer alice-secret"})
        try:
            r = fa2.get(url, use_cache=False)
            assert r.content == b"alice-data" and r.from_cache is True
            assert auth_seen[-1] == ("alice", "Bearer alice-secret")
        finally:
            fa2.close()
        fb2 = _fetcher(make_handler("bob"), cache_dir=tmp_path,
                       headers={"Authorization": "Bearer bob-secret"})
        try:
            r2 = fb2.get(url, use_cache=False)
            assert r2.content == b"bob-data" and r2.from_cache is True
            assert auth_seen[-1] == ("bob", "Bearer bob-secret")
        finally:
            fb2.close()
    finally:
        fa.close()
        fb.close()


def test_streaming_byte_cap_stops_early_and_closes_without_content_length():
    state = {"yielded": 0, "closed": False, "resp": None}

    def chunks():
        try:
            for _ in range(100):
                state["yielded"] += 1
                yield b"x" * 64
        finally:
            state["closed"] = True

    def handler(req):
        resp = httpx.Response(200, content=chunks(), headers={})
        state["resp"] = resp
        return resp

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="exceeds limit"):
            f.get("https://a.test/chunked", max_bytes=200)
    finally:
        f.close()
    assert state["yielded"] <= 4  # stopped immediately after crossing 200 bytes
    assert state["closed"] is True
    assert state["resp"].is_closed is True


def test_streaming_cap_applies_to_compressed_response():
    raw = b"A" * 5000
    compressed = gzip.compress(raw)
    assert len(compressed) < 200  # declared compressed length fits, decoded does not
    def handler(req):
        return httpx.Response(200, content=compressed, headers={
            "content-encoding": "gzip", "content-type": "application/octet-stream",
        })

    f = _fetcher(handler, cache_dir=None)
    try:
        with pytest.raises(httpx.HTTPError, match="exceeds limit"):
            f.get("https://a.test/gz", max_bytes=200)
    finally:
        f.close()


def test_redirect_response_body_not_read_and_stream_closed():
    state = {"yielded": 0, "closed": False, "resp": None}

    def redirect_body():
        try:
            for _ in range(50):
                state["yielded"] += 1
                yield b"R" * 1024
        finally:
            state["closed"] = True

    def handler(req):
        if req.url.path == "/r":
            resp = httpx.Response(302, headers={"location": "https://b.test/ok"},
                                  content=redirect_body())
            state["resp"] = resp
            return resp
        return httpx.Response(200, content=b"done")

    f = _fetcher(handler, cache_dir=None)
    try:
        r = f.get("https://a.test/r", allowed_hosts={"a.test", "b.test"}, max_bytes=100)
        assert r.content == b"done"
    finally:
        f.close()
    assert state["yielded"] == 0
    assert state["resp"] is not None and state["resp"].is_closed is True


def test_cross_origin_redirect_strips_auth_while_same_origin_keeps_it():
    seen = []

    def handler(req):
        seen.append((str(req.url), req.headers.get("authorization"), req.headers.get("x-api-key")))
        if req.url.host == "a.test" and req.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://b.test/final"})
        if req.url.host == "a.test" and req.url.path == "/same":
            return httpx.Response(302, headers={"location": "/next"})
        return httpx.Response(200, content=b"ok")

    f = _fetcher(handler, cache_dir=None,
                 headers={"Authorization": "Bearer SECRET", "X-Api-Key": "KEY"})
    try:
        assert f.get("https://a.test/start",
                     allowed_hosts={"a.test", "b.test"}).content == b"ok"
        assert seen[0][1] == "Bearer SECRET" and seen[0][2] == "KEY"
        assert seen[1][0].startswith("https://b.test/") and seen[1][1] is None and seen[1][2] is None
        seen.clear()
        assert f.get("https://a.test/same", allowed_hosts={"a.test"}).content == b"ok"
        assert seen[0][1] == "Bearer SECRET"
        assert seen[1][1] == "Bearer SECRET" and seen[1][2] == "KEY"
    finally:
        f.close()


def test_each_redirect_hop_acquires_its_own_host_bucket(monkeypatch):
    acquired = []

    class Bucket:
        def __init__(self, host): self.host = host
        def acquire(self, block=True):
            acquired.append(self.host)
            return True

    def handler(req):
        if req.url.host == "a.test":
            return httpx.Response(302, headers={"location": "https://b.test/final"})
        return httpx.Response(200, content=b"ok")

    f = _fetcher(handler, cache_dir=None)
    buckets = {}
    monkeypatch.setattr(f, "_bucket_for", lambda url: buckets.setdefault(
        httpx.URL(url).host, Bucket(httpx.URL(url).host)))
    try:
        f.get("https://a.test/start", allowed_hosts={"a.test", "b.test"})
    finally:
        f.close()
    assert acquired == ["a.test", "b.test"]


def test_cache_write_oserror_does_not_retry_http_request(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(200, content=b"ok")

    f = _fetcher(handler, cache_dir=tmp_path, max_retries=3)
    monkeypatch.setattr(f, "_write_cache", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    try:
        r = f.get("https://a.test/x")
        assert r.content == b"ok"
    finally:
        f.close()
    assert calls["n"] == 1


def test_error_messages_redact_query_credentials():
    assert "SECRET" not in _redact_url("https://a.test/x?token=SECRET&q=ok")
    assert "token=***" in _redact_url("https://a.test/x?token=SECRET&q=ok")

    def handler(req):
        return httpx.Response(500, content=b"err")

    f = _fetcher(handler, cache_dir=None, max_retries=0)
    try:
        with pytest.raises(httpx.HTTPError) as exc:
            f.get("https://a.test/x?api_key=TOPSECRET&token=XYZ&q=ok")
    finally:
        f.close()
    assert "TOPSECRET" not in str(exc.value) and "XYZ" not in str(exc.value)
    assert "api_key=***" in str(exc.value)


def test_fetcher_close_error_does_not_mask_body_exception(monkeypatch):
    f = Fetcher(cache_dir=None, rate_per_second=1000)
    monkeypatch.setattr(f, "close", lambda: (_ for _ in ()).throw(OSError("close boom")))
    with pytest.raises(ValueError, match="body failure"):
        with f:
            raise ValueError("body failure")
    # when no body exception, close error still surfaces
    f2 = Fetcher(cache_dir=None, rate_per_second=1000)
    monkeypatch.setattr(f2, "close", lambda: (_ for _ in ()).throw(OSError("close boom")))
    with pytest.raises(OSError, match="close boom"):
        with f2:
            pass
