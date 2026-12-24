"""HTTP request protection: timeout, retry with exponential backoff, rate
limiting, a descriptive User-Agent, and a content cache.

Implements the product spec §48 requirements. Concurrency is deliberately
conservative — we never hammer target sites.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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


def _cache_key(url: str, params: dict[str, Any] | None) -> str:
    payload = json.dumps({"url": url, "params": params}, sort_keys=True, ensure_ascii=False)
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
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers=self._headers,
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
            content = bytes.fromhex(meta["content_hex"])
            return FetchResult(
                url=meta["url"],
                status_code=meta["status_code"],
                content=content,
                content_type=meta.get("content_type"),
                from_cache=True,
                etag=meta.get("etag"),
                last_modified=meta.get("last_modified"),
            )
        except (OSError, ValueError, KeyError):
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
    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        use_cache: bool = True,
        max_retries: int | None = None,
    ) -> FetchResult:
        key = _cache_key(url, params)
        # force=True means "ignore the cache entirely" (T4.4 contract): no
        # shortcut AND no validators read from it — the network is always hit
        # and its response replaces the cache entry. Conditional revalidation
        # (P5) applies only to the use_cache=False refresh path, where the
        # caller wants the cached copy's validators sent but no shortcut.
        cached: FetchResult | None = None
        if not self._force:
            cached = self._read_cache(key) if self._cache_dir is not None else None
            if use_cache and cached is not None:
                return cached
        reval_headers: dict[str, str] = {}
        if cached is not None:
            if cached.etag:
                reval_headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                reval_headers["If-Modified-Since"] = cached.last_modified

        retries = max_retries if max_retries is not None else self._max_retries
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self._bucket_for(url).acquire()
            try:
                # Only pass headers when revalidating: minimal fake clients in
                # tests (get(url, params=...)) reject unknown kwargs, and the
                # plain path must stay signature-compatible with them.
                if reval_headers:
                    resp = self._client.get(url, params=params, headers=reval_headers)
                else:
                    resp = self._client.get(url, params=params)
                if resp.status_code == 304 and cached is not None:
                    # Validators still current: serve the cached body.
                    return cached
                if resp.status_code in (429, 500, 502, 503, 504):
                    # Server-busy / rate-limited: honor Retry-After, else backoff.
                    if attempt < retries:
                        _sleep(self._retry_after_delay(resp, attempt))
                        continue
                resp.raise_for_status()
                result = FetchResult(
                    url=str(resp.url),
                    status_code=resp.status_code,
                    content=resp.content,
                    content_type=resp.headers.get("content-type"),
                    http_version=getattr(resp, "http_version", None),
                    etag=resp.headers.get("etag"),
                    last_modified=resp.headers.get("last-modified"),
                )
                if use_cache:
                    self._write_cache(key, result)
                return result
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                if exc.response.status_code == 404:
                    # Permanent miss: do not retry, do not cache.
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
        raise httpx.HTTPError(f"Failed to fetch {url} after {retries + 1} attempts: {last_exc!r}") from last_exc

    def get_json(self, url: str, **kwargs: Any) -> Any:
        result = self.get(url, **kwargs)
        return json.loads(result.text)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
