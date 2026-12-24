"""TokenBucket / request-layer rate-limit contracts (Helium P0 remediation).

Deterministic fake clock (no wall-clock sleeps): sub-1 req/s rates must not
dead-lock, bursts stay bounded, non-blocking acquisition never pretends a token
was taken, and invalid rates fail fast.
"""
from __future__ import annotations

import math
import threading
import time

import httpx
import pytest

import pipeline.core.request as rq
from pipeline.core.request import Fetcher, TokenBucket


class FakeClock:
    """Virtual monotonic clock; sleep advances virtual time instantly."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(rq, "_monotonic", fake.monotonic)
    monkeypatch.setattr(rq, "_sleep", fake.sleep)
    return fake


def test_sub_one_rate_does_not_deadlock_and_respects_interval(clock):
    bucket = TokenBucket(0.5)
    assert bucket._capacity == 1.0
    # One-token initial burst, then one token every 2 seconds — never a hang.
    assert bucket.acquire() is True
    assert clock.sleeps == []
    assert bucket.acquire() is True
    assert bucket.acquire() is True
    assert clock.sleeps == [2.0, 2.0]
    assert clock.now == pytest.approx(1004.0)


def test_various_rates_never_over_admit(clock):
    for rate, expected_sleeps in ((2.0, [0.5, 0.5, 0.5]), (10.0, [0.1, 0.1])):
        clock.now = 1000.0
        clock.sleeps.clear()
        bucket = TokenBucket(rate)
        # initial burst equals capacity (rate >= 1)
        for _ in range(int(rate)):
            assert bucket.acquire() is True
        assert clock.sleeps == []
        for _ in expected_sleeps:
            assert bucket.acquire() is True
        assert clock.sleeps == pytest.approx(expected_sleeps)


def test_slow_rate_larger_wait(clock):
    bucket = TokenBucket(0.1)  # one token every 10 s
    assert bucket.acquire() is True
    assert bucket.acquire() is True
    assert clock.sleeps == [10.0]


def test_non_blocking_reports_false_and_consumes_nothing(clock):
    bucket = TokenBucket(0.5)
    assert bucket.acquire(block=False) is True
    assert bucket.acquire(block=False) is False  # no token available -> False
    assert clock.sleeps == []  # never slept
    # No token was deducted by the failed attempt: after exactly 2 s a token is there.
    clock.now += 2.0
    assert bucket.acquire(block=False) is True
    assert bucket.acquire(block=False) is False


@pytest.mark.parametrize("bad", [0, -1, -0.5, math.nan, math.inf, -math.inf, "1", None, True, False])
def test_invalid_rates_rejected(bad):
    with pytest.raises(ValueError, match="finite positive"):
        TokenBucket(bad)
    with pytest.raises(ValueError, match="finite positive"):
        Fetcher(rate_per_second=bad)


def test_fetcher_uses_sub_one_rate_without_hanging(tmp_path, clock):
    f = Fetcher(rate_per_second=0.5)
    f._client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"ok")),
        follow_redirects=True,
    )
    try:
        assert f.get("https://example.test/a").content == b"ok"
        assert clock.sleeps == []  # first token from the initial bucket
        assert f.get("https://example.test/b").content == b"ok"
        assert clock.sleeps == [2.0]  # same host bucket refills at 0.5 req/s
    finally:
        f.close()


def test_threaded_acquire_never_exceeds_burst():
    """Real-time lower bound: 20 threads against burst-10 / 10 req/s => >= 1 s."""
    bucket = TokenBucket(10.0)
    barrier = threading.Barrier(20)
    results: list[tuple[bool, float]] = []
    lock = threading.Lock()
    t0 = time.perf_counter()

    def worker():
        barrier.wait()
        ok = bucket.acquire()
        dt = time.perf_counter() - t0
        with lock:
            results.append((ok, dt))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert all(not t.is_alive() for t in threads)
    assert len(results) == 20 and all(ok for ok, _ in results)
    elapsed = max(dt for _, dt in results)
    assert elapsed >= 0.85  # (20 - 10) tokens / 10 per second
    # Token-bucket envelope: by time t at most capacity + rate*t acquisitions
    # (plus 1 slot of scheduling tolerance). Over-admission would break it.
    for k, (_, dt) in enumerate(sorted(results, key=lambda r: r[1]), start=1):
        assert k <= 10 + 10.0 * dt + 1.5, (k, dt)


def test_concurrent_cache_write_same_key(tmp_path):
    """Concurrent writers of one cache key use unique temp files — the result
    is always complete JSON and no temp file is left behind."""
    f = Fetcher(cache_dir=tmp_path, rate_per_second=1000)
    key = "same-key"
    errors: list[BaseException] = []

    def writer(n: int):
        try:
            f._write_cache(
                key,
                rq.FetchResult(
                    url="https://example.test/x", status_code=200,
                    content=f"payload-{n}".encode(), content_type="text/plain",
                ),
            )
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    path = f._cache_path(key)
    import json

    meta = json.loads(path.read_text("utf-8"))
    assert bytes.fromhex(meta["content_hex"]).startswith(b"payload-")
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    f.close()
