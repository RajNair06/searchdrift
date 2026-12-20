"""Tests for the Redis token-bucket rate limiter (real Redis, no mocks).

The Lua script's atomicity is the whole point, so it is tested against a
real Redis: a mock would only test the mock.
"""

import asyncio
import time

import pytest
from conftest import REDIS_URL
from redis.asyncio import Redis

from searchdrift.ratelimit import LocalRateLimiter, RateLimiter, bucket_shape


@pytest.mark.parametrize(
    ("per_minute", "capacity", "per_ms"),
    [(60, 6, 0.001), (300, 30, 0.005), (8, 1, 8 / 60_000), (1, 1, 1 / 60_000)],
)
def test_bucket_shape(per_minute, capacity, per_ms):
    # Capacity is 1/10 of the minute's limit, at least 1 (Firecrawl: 8/min → 1).
    assert bucket_shape(per_minute) == (capacity, pytest.approx(per_ms))


async def test_full_bucket_then_empty(limiter):
    """A new key is a full bucket: `capacity` calls pass, the next one must wait."""
    # Slow refill (1 token/s) so draining 6 tokens can't race a refill.
    capacity, per_ms = bucket_shape(60)  # 6 tokens, 1 token per 1000 ms

    results = [await limiter.try_acquire("v", 60) for _ in range(capacity)]
    wait_ms = await limiter.try_acquire("v", 60)

    assert results == [0] * capacity
    assert 0 < wait_ms <= 1 / per_ms  # at most one refill interval (1 s)


async def _drain(limiter, key: str, per_minute: int) -> int:
    """Take tokens until the bucket says "wait"; return that wait (ms).
    (Looping on the answer, not on `capacity`: tokens refill while we drain.)"""
    while (wait_ms := await limiter.try_acquire(key, per_minute)) == 0:
        pass
    return wait_ms


async def test_token_refills_after_the_wait(limiter):
    wait_ms = await _drain(limiter, "v", 600)  # 60 tokens, 1 per 100 ms

    await asyncio.sleep(wait_ms / 1000)

    assert await limiter.try_acquire("v", 600) == 0


async def test_buckets_are_per_key(limiter):
    """Each vendor has its own bucket: emptying Firecrawl's leaves Tavily's full."""
    assert await limiter.try_acquire("firecrawl", 8) == 0
    assert await limiter.try_acquire("firecrawl", 8) > 0
    assert await limiter.try_acquire("tavily", 8) == 0


async def test_50_concurrent_callers_get_exactly_capacity_tokens(limiter):
    """The race the Lua script prevents (same shape as the ledger's 50/10 test).

    50 callers ask at the same moment for a bucket of 5. Read-refill-take-write
    runs atomically inside Redis, so exactly 5 get a token. With separate
    GET/SET commands, several callers would read "5 left" and all take one.
    """
    capacity, per_ms = bucket_shape(50)  # 5 tokens, refill 1 per 1.2 s

    start = time.perf_counter()
    results = await asyncio.gather(*(limiter.try_acquire("v", 50) for _ in range(50)))
    elapsed_ms = (time.perf_counter() - start) * 1000

    granted = sum(1 for wait in results if wait == 0)
    # The invariant: never more than the bucket held + what refilled meanwhile.
    # (Usually exactly 5; a slow cold start may legitimately refill a 6th.)
    assert capacity <= granted <= capacity + int(elapsed_ms * per_ms)


async def test_two_workers_share_one_bucket(redis, limiter):
    """Two processes = two Redis connections, same key → one shared limit.
    (A per-process limiter would give each worker its own full bucket.)"""
    other_client = Redis.from_url(REDIS_URL)
    try:
        other_worker = RateLimiter(other_client, prefix=limiter._prefix)
        assert await limiter.try_acquire("v", 8) == 0  # worker A takes the only token
        assert await other_worker.try_acquire("v", 8) > 0  # worker B must wait
    finally:
        await other_client.aclose()


async def test_acquire_waits_for_a_token(limiter):
    await _drain(limiter, "v", 120)  # 12 tokens, 1 per 500 ms

    start = time.perf_counter()
    await limiter.acquire("v", 120)
    waited = time.perf_counter() - start

    assert 0.2 < waited < 1.0  # ~one refill interval: not instant, not stuck


async def test_idle_bucket_key_expires(redis, limiter):
    """No stale keys: the key's TTL is the time to refill to full (+1 s)."""
    await limiter.try_acquire("v", 60)  # capacity 6, 1 token/s → full again in 6 s

    ttl_ms = await redis.pttl(f"{limiter._prefix}:v")

    assert 6_000 < ttl_ms <= 7_000


async def test_ping_fails_when_redis_is_down():
    dead = Redis.from_url("redis://localhost:1/0")  # nothing listens on port 1
    try:
        with pytest.raises(Exception):  # noqa: B017 (any connection error)
            await RateLimiter(dead).ping()
    finally:
        await dead.aclose()


# ---------------------------------------------------------------------------
# LocalRateLimiter: the same bucket without Redis
# ---------------------------------------------------------------------------


def test_local_bucket_empties_and_refills():
    now = 0.0
    limiter = LocalRateLimiter(clock=lambda: now)

    assert [limiter.try_acquire("v", 60) for _ in range(6)] == [0] * 6  # capacity 60 // 10
    assert limiter.try_acquire("v", 60) == 1000  # 1 token per second
    assert limiter.try_acquire("other", 60) == 0  # one bucket per vendor
    now = 1.0
    assert limiter.try_acquire("v", 60) == 0
    now = 1000.0  # a long pause refills to capacity, not beyond
    assert [limiter.try_acquire("v", 60) for _ in range(7)] == [0] * 6 + [1000]
