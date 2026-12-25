"""HTTP request protection: timeout, retry with exponential backoff, rate
limiting, a descriptive User-Agent, and a content cache.

Implements the product spec §48 requirements. Concurrency is deliberately
conservative — we never hammer target sites.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import os
import random
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

import httpx

from .config import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RATE_PER_SECOND,
    DEFAULT_TIMEOUT,
    DEFAULT_USER_AGENT,
)

logger = logging.getLogger(__name__)

# Indirection for tests: a deterministic fake clock can patch these two names
# without touching the interpreter-wide `time` module.
_monotonic = time.monotonic
_sleep = time.sleep


def _validate_rate(rate_per_second: float) -> float:
    """Return a finite positive rate, or raise ValueError.

    ``bool`` is rejected explicitly (it is an ``int`` subclass). NaN/inf and
    zero/negative rates would make TokenBucket wait forever or divide by zero,
    so they fail fast at construction instead of silently hanging a sync.
    """
    if isinstance(rate_per_second, bool) or not isinstance(rate_per_second, (int, float)):
        raise ValueError(f"rate_per_second must be a finite positive number, got {rate_per_second!r}")
    rate = float(rate_per_second)
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError(f"rate_per_second must be a finite positive number, got {rate_per_second!r}")
    return rate


class TokenBucket:
    """Thread-safe token bucket for rate limiting.

    The capacity is at least one token, so a sub-1 req/s rate (e.g. 0.5) still
    accumulates a whole token after waiting instead of blocking forever.
    ``acquire()`` blocks until a token is taken and returns True; with
    ``block=False`` it never sleeps and returns False when no token is
    available (the caller must not assume a token was acquired in that case).
    """

    def __init__(self, rate_per_second: float) -> None:
        self._rate = _validate_rate(rate_per_second)
        self._capacity = max(1.0, self._rate)
        self._tokens = self._capacity
        self._updated = _monotonic()
        self._lock = threading.Lock()

    def acquire(self, block: bool = True) -> bool:
        while True:
            with self._lock:
                now = _monotonic()
                self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
                self._updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True
                if not block:
                    return False
                wait = (1.0 - self._tokens) / self._rate
            _sleep(wait)


def _backoff_delay(attempt: int, base: float = 0.8, max_delay: float = 20.0) -> float:
    """Exponential backoff with jitter: base * 2^attempt, capped, randomized."""
    delay = min(base * (2 ** attempt), max_delay)
    jitter = delay * (0.5 + random.random() * 0.5)
    return jitter


_SENSITIVE_HEADER_HINTS = ("auth", "token", "key", "secret", "cookie", "session", "credential")
_SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "refresh_token", "id_token", "key", "api_key", "apikey",
    "secret", "password", "passwd", "pwd", "auth", "authorization", "signature", "sig",
    "credential", "credentials", "session", "sessionid",
}


def _is_sensitive_header(name: str) -> bool:
    low = name.strip().lower()
    if low == "user-agent":
        return False
    return low in {"authorization", "proxy-authorization", "cookie", "set-cookie"} \
        or any(hint in low for hint in _SENSITIVE_HEADER_HINTS)


def _header_identity(headers: dict[str, str] | None) -> str:
    if not headers:
        return ""
    items = sorted(
        (k.strip().lower(), str(v))
        for k, v in headers.items() if _is_sensitive_header(k)
    )
    if not items:
        return ""
    payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _redact_url(url: str) -> str:
    """Redact credential-looking query parameter values for error messages."""
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        redacted_segments = []
        for segment in parts.query.split("&"):
            key, sep, _value = segment.partition("=")
            low = key.strip().lower()
            if sep and (low in _SENSITIVE_QUERY_KEYS or any(
                hint in low for hint in ("token", "secret", "password", "api_key")
            )):
                redacted_segments.append(f"{key}=***")
            else:
                redacted_segments.append(segment)
        return urlunsplit((parts.scheme, parts.netloc, parts.path,
                           "&".join(redacted_segments), parts.fragment))
    except Exception:  # noqa: BLE001
        return url.split("?", 1)[0] + ("?***" if "?" in url else "")


def _redact_text(text: str) -> str:
    out = text
    for key in sorted(_SENSITIVE_QUERY_KEYS):
        # redact query-string-like key=value occurrences without parsing URLs
        import re

        out = re.sub(rf"([?&]{re.escape(key)}=)[^&\s'\"]+", r"\1***", out, flags=re.IGNORECASE)
    return out


@contextmanager
def _open_http_stream(client: Any, url: str, *, params: Any, headers: dict[str, str]):
    """Use httpx streaming when available; tolerate minimal fake clients used
    by callers/tests that only implement get()."""
    if hasattr(client, "stream"):
        with client.stream("GET", url, params=params, headers=headers) as resp:
            yield resp
    else:
        yield client.get(url, params=params)


def _close_response_stream(resp: Any) -> None:
    """Close a streaming response and any underlying generator stream.

    httpx's IteratorByteStream does not close its source generator in
    ``close()``; explicitly closing the generator releases sockets/iterators
    immediately when a byte limit aborts a download.
    """
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass
    stream = getattr(resp, "stream", None)
    inner = getattr(stream, "_stream", None)
    gen = getattr(inner, "_stream", None)
    for obj in (inner, gen):
        close = getattr(obj, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def _cache_key(url: str, params: dict[str, Any] | None, identity: str = "") -> str:
    payload_obj: dict[str, Any] = {"url": url, "params": params}
    if identity:
        payload_obj["identity"] = identity
    payload = json.dumps(payload_obj, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class FetchResult:
    url: str
    status_code: int
    content: bytes
    content_type: str | None
    from_cache: bool = False
    http_version: str | None = None
    etag: str | None = None
    last_modified: str | None = None

    @property
    def text(self) -> str:
        """Best-effort UTF-8 decode of content."""
        if self.content_type and "charset=" in self.content_type:
            charset = self.content_type.split("charset=")[-1].strip().strip('"')
            try:
                return self.content.decode(charset, errors="replace")
            except LookupError:
                pass
        return self.content.decode("utf-8", errors="replace")


class Fetcher:
    """Rate-limited, retrying, cached HTTP fetcher."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        rate_per_second: float = DEFAULT_RATE_PER_SECOND,
        user_agent: str = DEFAULT_USER_AGENT,
        cache_dir: Path | None = None,
        max_concurrency: int = 2,
        headers: dict[str, str] | None = None,
        force: bool = False,
    ) -> None:
        self._rate_per_second = _validate_rate(rate_per_second)
        self._buckets: dict[str, TokenBucket] = {}
        self._buckets_lock = threading.Lock()
        self._timeout = timeout
        self._max_retries = max_retries
        self._force = force
        self._headers = {"User-Agent": user_agent}
        if headers:
            self._headers.update(headers)
        self._cache_dir = cache_dir
        # Client defaults hold only the User-Agent; all request headers are
        # supplied per hop so cross-origin redirects can strip credentials
        # without httpx merging a client-level Authorization back in.
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=False,  # redirects are followed per-hop in get()
            headers={"User-Agent": user_agent},
            limits=httpx.Limits(max_connections=max_concurrency, max_keepalive_connections=max_concurrency),
        )
        self._last_request_at = 0.0
        self._lock = threading.Lock()

    # ---- rate limiting / retry helpers ---------------------------------
    def _bucket_for(self, url: str) -> TokenBucket:
        """Per-host token bucket (P5): one slow host must not starve others,
        and a burst against one host stays bounded. Falls back to a single
        shared bucket for unparseable URLs."""
        host = urlparse(url).hostname or ""
        with self._buckets_lock:
            bucket = self._buckets.get(host)
            if bucket is None:
                bucket = TokenBucket(self._rate_per_second)
                self._buckets[host] = bucket
            return bucket

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int]:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        try:
            port = parts.port
        except ValueError:
            port = None
        if port is None:
            port = 443 if scheme == "https" else 80
        return scheme, host, port

    def _request_headers(self, *, validators: dict[str, str] | None = None,
                         strip_sensitive: bool = False) -> dict[str, str]:
        out = dict(self._headers)
        if strip_sensitive:
            out = {k: v for k, v in out.items() if not _is_sensitive_header(k)}
        if validators:
            out.update(validators)
        return out

    @staticmethod
    def _retry_after_delay(resp: Any, attempt: int) -> float:
        """Honor Retry-After on 429/503 (seconds form, capped); else backoff."""
        raw = ""
        try:
            raw = resp.headers.get("retry-after", "") or ""
        except Exception:
            raw = ""
        text = raw.strip()
        if text.isdigit():
            return min(float(int(text)), 120.0)
        # HTTP-date form: fall back to exponential backoff rather than parsing.
        return _backoff_delay(attempt)

    # ---- cache helpers -------------------------------------------------
    def _cache_path(self, key: str) -> Path:
        assert self._cache_dir is not None
        return self._cache_dir / f"{key}.cache"

    def _read_cache(self, key: str) -> FetchResult | None:
        if self._cache_dir is None:
            return None
        path = self._cache_path(key)
        try:
            if not path.exists():
                return None
            meta = json.loads(path.read_text("utf-8"))
            # Valid JSON with the wrong shape/types is not a cache hit: reject
            # safely instead of raising TypeError/AttributeError mid-fetch.
            if not isinstance(meta, dict):
                return None
            url = meta.get("url")
            status = meta.get("status_code")
            content_hex = meta.get("content_hex")
            if not isinstance(url, str) or not url:
                return None
            if isinstance(status, bool) or not isinstance(status, int):
                return None
            if not isinstance(content_hex, str):
                return None
            for opt in ("content_type", "etag", "last_modified"):
                if meta.get(opt) is not None and not isinstance(meta.get(opt), str):
                    return None
            content = bytes.fromhex(content_hex)
            return FetchResult(
                url=url,
                status_code=status,
                content=content,
                content_type=meta.get("content_type"),
                from_cache=True,
                etag=meta.get("etag"),
                last_modified=meta.get("last_modified"),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _write_cache(self, key: str, result: FetchResult) -> None:
        if self._cache_dir is None:
            return
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            meta = {
                "url": result.url,
                "status_code": result.status_code,
                "content_type": result.content_type,
                "content_hex": result.content.hex(),
                "etag": result.etag,
                "last_modified": result.last_modified,
            }
            path = self._cache_path(key)
            # Unique temp file per writer: concurrent threads fetching the same
            # URL must never race over one fixed .tmp name (one could replace
            # or unlink the other's partial file before os.replace).
            fd, tmp_name = tempfile.mkstemp(
                dir=self._cache_dir, prefix=f".{path.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(meta))
                os.replace(tmp_name, path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError:
            logger.warning("Failed to write HTTP cache for %s", result.url)

    # ---- fetch ----------------------------------------------------------
    @staticmethod
    def _check_url(url: str, allowed_hosts: set[str] | None = None) -> None:
        """Validate scheme/host before a request (and on every redirect hop).

        Only http/https are permitted. localhost, private/link-local/loopback
        IPs and non-approved hosts are rejected before any connection is made.
        """
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise httpx.HTTPError(f"refusing non-http(s) or hostless URL: {_redact_url(url)!r}")
        host = parsed.hostname.lower().rstrip(".")
        if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
            raise httpx.HTTPError(f"refusing local/private target: {_redact_url(url)!r}")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
            or ip.is_multicast or ip.is_unspecified
        ):
            raise httpx.HTTPError(f"refusing private/loopback target: {_redact_url(url)!r}")
        if allowed_hosts is not None:
            allowed = {h.lower().rstrip(".") for h in allowed_hosts}
            if host not in allowed:
                raise httpx.HTTPError(
                    f"host {host!r} is not in the allowed host set for this request "
                    f"({_redact_url(url)!r})"
                )

    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
        max_retries: int | None = None,
        allowed_hosts: set[str] | None = None,
        max_redirects: int = 5,
        max_bytes: int | None = None,
    ) -> FetchResult:
        identity = _header_identity(self._headers)
        key = _cache_key(url, params, identity)
        cached: FetchResult | None = None
        if not self._force:
            cached = self._read_cache(key) if self._cache_dir is not None else None
            if cached is not None and use_cache:
                # A cache hit is still subject to the current request policy:
                # initial URL and the final (possibly redirected) cached URL.
                self._check_url(url, allowed_hosts)
                self._check_url(cached.url, allowed_hosts)
                if max_bytes is not None and len(cached.content) > max_bytes:
                    raise httpx.HTTPError(
                        f"cached response {len(cached.content)} bytes exceeds limit {max_bytes}"
                    )
                return cached
            if cached is not None and max_bytes is not None and len(cached.content) > max_bytes:
                cached = None  # forced refresh may replace an oversized entry
        reval_headers: dict[str, str] = {}
        if cached is not None:
            if cached.etag:
                reval_headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                reval_headers["If-Modified-Since"] = cached.last_modified

        retries = max_retries if max_retries is not None else self._max_retries
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                current_url = url
                current_params = params
                first = True
                redirects = 0
                strip_sensitive = False
                original_origin = self._origin(url)
                while True:
                    self._check_url(current_url, allowed_hosts)
                    # every actual HTTP request (including each redirect hop)
                    # consumes a token for its own target host
                    self._bucket_for(current_url).acquire()
                    req_headers = self._request_headers(
                        validators=reval_headers if first else None,
                        strip_sensitive=strip_sensitive,
                    )
                    redirect_next: str | None = None
                    retry_delay: float | None = None
                    result: FetchResult | None = None
                    with _open_http_stream(
                        self._client, current_url, params=current_params, headers=req_headers
                    ) as resp:
                        # validate any history if a custom client auto-followed
                        for h in (getattr(resp, "history", None) or []):
                            h_url = str(getattr(h, "url", ""))
                            if h_url:
                                self._check_url(h_url, allowed_hosts)
                        status = resp.status_code
                        if status in (301, 302, 303, 307, 308):
                            loc = (resp.headers.get("location") or "").strip()
                            if loc:
                                redirects += 1
                                if redirects > max_redirects:
                                    raise httpx.HTTPError(
                                        f"too many redirects (> {max_redirects}) fetching "
                                        f"{_redact_url(url)}"
                                    )
                                next_url = urljoin(current_url, loc)
                                self._check_url(next_url, allowed_hosts)
                                if self._origin(next_url) != original_origin:
                                    strip_sensitive = True
                                _close_response_stream(resp)
                                redirect_next = next_url
                        else:
                            self._check_url(str(getattr(resp, "url", current_url)), allowed_hosts)
                            if status == 304:
                                _close_response_stream(resp)
                                if cached is not None:
                                    if max_bytes is not None and len(cached.content) > max_bytes:
                                        raise httpx.HTTPError(
                                            f"cached response {len(cached.content)} bytes exceeds "
                                            f"limit {max_bytes}"
                                        )
                                    return cached
                                raise httpx.HTTPError(
                                    "received 304 Not Modified without a valid cached response"
                                )
                            if status in (429, 500, 502, 503, 504) and attempt < retries:
                                retry_delay = self._retry_after_delay(resp, attempt)
                                _close_response_stream(resp)
                            else:
                                if status >= 400:
                                    _close_response_stream(resp)
                                resp.raise_for_status()
                                if max_bytes is not None:
                                    declared = resp.headers.get("content-length")
                                    if declared is not None:
                                        try:
                                            if int(declared) > max_bytes:
                                                _close_response_stream(resp)
                                                raise httpx.HTTPError(
                                                    f"response Content-Length {declared} exceeds "
                                                    f"limit {max_bytes}"
                                                )
                                        except ValueError:
                                            pass
                                chunks: list[bytes] = []
                                total = 0
                                byte_iter = (
                                    resp.iter_bytes()
                                    if hasattr(resp, "iter_bytes")
                                    else iter([getattr(resp, "content", b"")])
                                )
                                try:
                                    for chunk in byte_iter:
                                        total += len(chunk)
                                        if max_bytes is not None and total > max_bytes:
                                            raise httpx.HTTPError(
                                                f"response body exceeds limit {max_bytes}"
                                            )
                                        chunks.append(chunk)
                                finally:
                                    close_iter = getattr(byte_iter, "close", None)
                                    if close_iter is not None:
                                        try:
                                            close_iter()
                                        except Exception:  # noqa: BLE001
                                            pass
                                    _close_response_stream(resp)
                                result = FetchResult(
                                    url=str(resp.url),
                                    status_code=status,
                                    content=b"".join(chunks),
                                    content_type=resp.headers.get("content-type"),
                                    http_version=getattr(resp, "http_version", None),
                                    etag=resp.headers.get("etag"),
                                    last_modified=resp.headers.get("last-modified"),
                                )
                    if redirect_next is not None:
                        current_url = redirect_next
                        current_params = None
                        first = False
                        continue
                    if retry_delay is not None:
                        _sleep(retry_delay)
                        break  # next retry attempt
                    if result is None:
                        raise httpx.HTTPError(f"no response for {_redact_url(url)}")
                    if use_cache or not self._force:
                        try:
                            self._write_cache(key, result)
                        except OSError as cache_exc:
                            # A cache write failure must not cause a duplicate
                            # HTTP request/retry of an already-successful GET.
                            logger.warning(
                                "Failed to write HTTP cache for %s: %s",
                                _redact_url(result.url), cache_exc,
                            )
                    return result
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                status = exc.response.status_code if exc.response is not None else None
                if status is not None and 400 <= status < 500 and status not in (408, 429):
                    raise
                if attempt < retries:
                    _sleep(_backoff_delay(attempt))
                    continue
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < retries:
                    _sleep(_backoff_delay(attempt))
                    continue
            except Exception as exc:  # pragma: no cover - defensive
                last_exc = exc
                if attempt < retries:
                    _sleep(_backoff_delay(attempt))
                    continue
        raise httpx.HTTPError(
            f"Failed to fetch {_redact_url(url)} after {retries + 1} attempts: "
            f"{_redact_text(repr(last_exc))}"
        ) from last_exc

    def get_json(self, url: str, **kwargs: Any) -> Any:
        result = self.get(url, **kwargs)
        return json.loads(result.text)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self.close()
        except Exception as close_exc:  # noqa: BLE001
            if exc_type is None:
                raise
            logger.warning(
                "Fetcher.close failed while handling %s: %s", exc_type.__name__, close_exc
            )
        return None
