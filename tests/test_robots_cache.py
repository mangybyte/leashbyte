"""Robots cache tests: one slow site must not delay other sites.

Covers finding L10 of the December review: a per-site lock, results kept
for one hour, and at most 1,000 cached results.
"""

import asyncio
import socket
import time
from urllib.parse import urlsplit

import httpx
import pytest

from leashbyte.config import Settings
from leashbyte.errors import LeashByteError
from leashbyte.fetch import Downloaded, Fetcher, HostThrottle


def make_settings(**overrides) -> Settings:
    values = {
        "api_key": "test-only-key",
        "respect_robots": True,
        "fetch_min_host_interval_seconds": 0,
    }
    values.update(overrides)
    return Settings(**values)


def dns_answer(address: str, port: int = 80):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (address, port),
        )
    ]


def robots_response(url: str) -> Downloaded:
    return Downloaded(
        source_url=url,
        final_url=url,
        status=200,
        headers=httpx.Headers({"content-type": "text/plain"}),
        body=b"User-agent: *\nAllow: /\n",
    )


async def test_a_slow_site_does_not_delay_other_sites(monkeypatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, family, kind: dns_answer("93.184.216.34", port)
    )
    fetcher = Fetcher(make_settings())

    async def fake_download(url: str, timeout: float, max_bytes: int) -> Downloaded:
        if urlsplit(url).netloc == "slow.example":
            await asyncio.sleep(2)
        return robots_response(url)

    monkeypatch.setattr(fetcher, "download", fake_download)

    slow = asyncio.create_task(fetcher.check_robots("http://slow.example/page", 10, 100_000))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await fetcher.check_robots("http://fast.example/page", 10, 100_000)
    elapsed = time.monotonic() - started
    await slow

    assert elapsed < 1.0, f"the fast site waited {elapsed:.2f} s for the slow site"


async def test_cached_results_expire_after_one_hour_and_the_cache_stays_bounded(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, family, kind: dns_answer("93.184.216.34", port)
    )
    fetcher = Fetcher(make_settings())
    downloads: list[str] = []

    async def fake_download(url: str, timeout: float, max_bytes: int) -> Downloaded:
        downloads.append(url)
        return robots_response(url)

    monkeypatch.setattr(fetcher, "download", fake_download)

    await fetcher.check_robots("http://a.example/page", 10, 100_000)
    await fetcher.check_robots("http://a.example/page", 10, 100_000)
    assert len(downloads) == 1, "a fresh cached result was downloaded again"

    origin = "http://a.example"
    stored_at, parser = fetcher.robots[origin]
    fetcher.robots[origin] = (time.monotonic() - 3601, parser)
    await fetcher.check_robots("http://a.example/page", 10, 100_000)
    assert len(downloads) == 2, "an expired result was not downloaded again"

    for i in range(1000):
        await fetcher.check_robots(f"http://s{i}.example/page", 10, 100_000)
    assert len(fetcher.robots) <= 1000, "the cache grew past 1,000 results"


async def test_robots_locks_stay_bounded(monkeypatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, family, kind: dns_answer("93.184.216.34", port)
    )
    fetcher = Fetcher(make_settings())

    async def fake_download(url: str, timeout: float, max_bytes: int) -> Downloaded:
        return robots_response(url)

    monkeypatch.setattr(fetcher, "download", fake_download)

    for i in range(1200):
        await fetcher.check_robots(f"http://s{i}.example/page", 10, 100_000)
    assert len(fetcher.robots_locks) <= 1000, "robots_locks grew past the cache limit"


async def test_throttle_lock_dicts_stay_bounded() -> None:
    throttle = HostThrottle(0)
    for i in range(1200):
        await throttle.wait(f"h{i}.example")
    assert len(throttle.locks) <= 1000, "HostThrottle.locks grew past the limit"
    assert len(throttle.last_started) <= 1000, "last_started grew past the limit"


async def test_a_held_lock_with_a_waiter_survives_the_prune() -> None:
    throttle = HostThrottle(0)
    for i in range(999):
        await throttle.wait(f"idle{i}.example")
    # Hold one lock directly and queue a real waiter on it. The held host
    # is seeded oldest, so a prune that read every lock as idle would drop
    # it first and the test would fail.
    slow = throttle.locks.setdefault("slow.example", asyncio.Lock())
    await slow.acquire()
    throttle.last_started["slow.example"] = -1.0
    waiting = asyncio.create_task(throttle.wait("slow.example"))
    await asyncio.sleep(0)
    assert slow.locked(), "the held lock is not held"
    assert slow._waiters, "the waiter did not queue on the lock"
    await throttle.wait("new.example")
    assert "slow.example" in throttle.locks, "a held lock with a waiter was pruned"
    assert len(throttle.locks) == 1000, f"the lock dict holds {len(throttle.locks)} entries"
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    slow.release()


async def test_a_blocked_robots_fetch_does_not_grow_the_lock_dict(monkeypatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda host, port, family, kind: dns_answer("93.184.216.34", port)
    )
    fetcher = Fetcher(make_settings())

    async def blocked(url: str, timeout: float, max_bytes: int) -> Downloaded:
        raise LeashByteError(403, "blocked_host", "The host is not on the list.")

    monkeypatch.setattr(fetcher, "download", blocked)

    for i in range(200):
        with pytest.raises(LeashByteError):
            await fetcher.check_robots(f"http://b{i}.example/page", 10, 100_000)
    assert len(fetcher.robots_locks) <= 1, "a run of blocked fetches grew the lock dict"
    assert len(fetcher.robots) == 0, "a blocked fetch stored a cache row"
