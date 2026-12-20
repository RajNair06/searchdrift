"""Rate limiter: one token bucket per vendor.

RateLimiter keeps the buckets in Redis, for any number of workers.
LocalRateLimiter keeps them in memory, for exactly one worker and no Redis.

Every worker asks the SAME Redis bucket before a live call, so N workers
together stay under a vendor's limit (a per-process limiter would allow N×).

Token bucket: a bucket holds up to `capacity` tokens and refills at a steady
rate. A call takes one token; with none left, it waits until one has refilled.

Why the whole check runs as ONE Lua script inside Redis:
read tokens → refill → take one → write back must be atomic. Done as separate
commands from Python, two workers could both read "1 token left" and both
take it (the same race the ledger prevents with FOR UPDATE). Redis runs a Lua
script start-to-finish with no other command in between.

Why Redis TIME (the server's clock) instead of each worker's clock:
every worker computes the refill from one shared clock, so clock skew
between machines can't create or destroy tokens.

Losing the bucket state is harmless (docs/project.md: not an entity): an
empty key just means a full bucket, which is still within the limit.
"""

import asyncio
import math
import time
from typing import Protocol

from redis.asyncio import Redis

# KEYS[1] = bucket key; ARGV[1] = capacity (tokens); ARGV[2] = refill (tokens per ms)
# Returns 0 if a token was taken, else how many ms until one is available.
_TOKEN_BUCKET = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1]) or capacity   -- no key yet = full bucket
local ts = tonumber(state[2]) or now

tokens = math.min(capacity, tokens + (now - ts) * rate)

local wait = 0
if tokens >= 1 then
  tokens = tokens - 1
else
  wait = math.ceil((1 - tokens) / rate)
end

redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
-- An idle bucket refills to full and expires: no stale keys pile up.
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / rate) + 1000)
return wait
"""


def bucket_shape(per_minute: int) -> tuple[int, float]:
    """(capacity, refill tokens per ms) for a per-minute limit.

    Capacity is ~1/10 of the minute's limit, not the full limit. A token
    bucket can send `capacity` at once AND keep refilling, so within any one
    minute it may send up to capacity + per_minute. With capacity = per_minute
    that is 2× the limit; with per_minute/10 it is at most 1.1×.
    """
    return max(1, per_minute // 10), per_minute / 60_000


class Limiter(Protocol):
    """What the runner needs from a rate limiter."""

    async def ping(self) -> None: ...

    async def acquire(self, key: str, per_minute: int) -> None: ...


class RateLimiter:
    """Per-key token buckets shared by every process that uses the same Redis."""

    def __init__(self, redis: Redis, prefix: str = "searchdrift:ratelimit"):
        self._redis = redis
        self._prefix = prefix
        # register_script: sends the script once, then calls it by its SHA.
        self._script = redis.register_script(_TOKEN_BUCKET)

    async def ping(self) -> None:
        """Raise if Redis is unreachable. Called before a live run starts, so
        a Redis outage fails the run up front instead of after the first
        credit is already reserved."""
        await self._redis.ping()

    async def try_acquire(self, key: str, per_minute: int) -> int:
        """Take one token if available. Returns 0 on success, else ms to wait."""
        capacity, rate = bucket_shape(per_minute)
        return int(await self._script(keys=[f"{self._prefix}:{key}"], args=[capacity, repr(rate)]))

    async def acquire(self, key: str, per_minute: int) -> None:
        """Wait until a token is available, then take it.

        Call this with NO database transaction open: waiting here can take
        seconds (Firecrawl: one call every 7.5 s).
        """
        # Polling is right here: the bucket lives in Redis and other processes
        # change it, so there is no in-process Event to wait on.
        while (wait_ms := await self.try_acquire(key, per_minute)) > 0:  # noqa: ASYNC110
            # Another worker may grab the refilled token first; then we retry.
            await asyncio.sleep(wait_ms / 1000)


class LocalRateLimiter:
    """The same token buckets in this process's memory: no Redis needed.

    Only correct while this is the ONLY process making live calls: two of
    these would each allow the full rate. pipeline.open_limiter enforces that.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock  # monotonic: never jumps when the system time is adjusted
        self._buckets: dict[str, tuple[float, float]] = {}  # key → (tokens, time)

    async def ping(self) -> None:
        pass  # nothing to reach

    def try_acquire(self, key: str, per_minute: int) -> int:
        """Take one token if available. Returns 0 on success, else ms to wait.

        No lock or script needed: there is no `await` in here, so no other
        task of this process can run in between.
        """
        capacity, rate = bucket_shape(per_minute)
        now = self._clock()
        tokens, then = self._buckets.get(key, (capacity, now))
        tokens = min(capacity, tokens + (now - then) * 1000 * rate)
        wait = 0
        if tokens >= 1:
            tokens -= 1
        else:
            wait = max(1, math.ceil((1 - tokens) / rate))
        self._buckets[key] = (tokens, now)
        return wait

    async def acquire(self, key: str, per_minute: int) -> None:
        """Wait until a token is available, then take it."""
        while (wait_ms := self.try_acquire(key, per_minute)) > 0:  # noqa: ASYNC110
            await asyncio.sleep(wait_ms / 1000)
