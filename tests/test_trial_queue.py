"""The job queue: several workers, dead workers, late workers.

These tests need separate, really committed transactions (workers must see
each other's rows), so they can't use the rolled-back `db` fixture. The
`queue` fixture builds its own vendor and gold set and deletes them after.
Every worker here is limited to the test's own run (run_id), so running the
tests on a development database can't touch real runs.
"""

import asyncio
import json
import time
import uuid
from datetime import timedelta

import pytest
from conftest import REDIS_URL
from sqlalchemy import delete, func, select, text, update

import searchdrift.runner as runner_module
import searchdrift.trial_queue as queue_module
from searchdrift.config import get_settings
from searchdrift.db import open_database
from searchdrift.enums import ErrorKind, LedgerState, RunMode, RunStatus, TrialStatus
from searchdrift.ledger import reserve_credit
from searchdrift.models import Cassette, GoldSet, LedgerEntry, Question, Run, Score, Trial, Vendor
from searchdrift.pipeline import open_limiter
from searchdrift.ratelimit import LocalRateLimiter, RateLimiter
from searchdrift.runner import RunConfig, RunError, create_run, execute_run, run_worker, work_once
from searchdrift.trial_queue import MAX_ATTEMPTS, claim_trial, reclaim_expired
from searchdrift.vendors import _ADAPTERS, TavilyAdapter

VENDOR = "test-queue"
OK = json.dumps({"results": [{"url": "https://a.example", "title": "Linus Torvalds"}]})


class Queue:
    """One test's sessions, and shortcuts to create runs and read results."""

    def __init__(self, sessions, gold_set_id):
        self.sessions, self.gold_set_id = sessions, gold_set_id

    async def run(self, repeats: int) -> uuid.UUID:
        """A pending live run with `repeats` trials (1 question, 1 vendor)."""
        async with self.sessions() as db:
            config = RunConfig(mode=RunMode.LIVE, vendors=[VENDOR], repeats=repeats)
            run = await create_run(db, self.gold_set_id, config, code_version="test")
            await db.commit()
            return run.id

    async def all(self, query) -> list:
        async with self.sessions() as db:
            return list((await db.scalars(query)).all())

    async def trials(self, run_id) -> list[Trial]:
        return await self.all(select(Trial).where(Trial.run_id == run_id))

    async def ledger(self) -> list[tuple[int, LedgerState]]:
        rows = await self.all(select(LedgerEntry).where(LedgerEntry.vendor_id == VENDOR))
        return sorted((e.attempt, e.state) for e in rows)

    async def status(self, run_id) -> RunStatus:
        return (await self.all(select(Run.status).where(Run.id == run_id)))[0]

    async def expire_leases(self) -> None:
        """What 60 s of silence looks like to the other workers."""
        async with self.sessions() as db:
            await db.execute(
                update(Trial)
                .where(Trial.vendor_id == VENDOR, Trial.status == TrialStatus.RUNNING)
                .values(lease_expires_at=func.now() - timedelta(minutes=1))
            )
            await db.commit()

    async def execute(self, run_id, client, limiter=None):
        async with self.sessions() as db:
            return await execute_run(db, run_id, {VENDOR: client}, limiter or NoLimit())


class NoLimit:
    async def ping(self): ...

    async def acquire(self, key, per_minute): ...


class Client:
    """A fake vendor. `before` runs inside each call (to wait, crash, ...)."""

    def __init__(self, before=None, body=OK):
        self.before, self.body, self.calls = before, body, 0

    async def send(self, request):
        self.calls += 1
        if self.before:
            await self.before()
        return 200, self.body, 42


@pytest.fixture
async def queue(monkeypatch):
    monkeypatch.setitem(_ADAPTERS, VENDOR, TavilyAdapter())
    monkeypatch.setattr(runner_module, "POLL_SECONDS", 0.02)
    async with open_database(get_settings().database_url) as sessions:
        async with sessions() as db:
            db.add(
                Vendor(
                    id=VENDOR,
                    enabled=True,
                    credits_per_call=1,
                    usd_per_call=0,
                    budget_credits=100,
                    budget_period="total",
                )
            )
            gold_set = GoldSet(
                version=88801,
                description="queue test",
                status="frozen",
                frozen_at=func.now(),
                content_hash="test",
            )
            db.add(gold_set)
            await db.flush()
            db.add(
                Question(
                    gold_set_id=gold_set.id,
                    key="linux-creator",
                    text="Who created Linux?",
                    scoring_unit="entities",
                    gold=[{"name": "Linus Torvalds", "aliases": ["Linus Torvalds"]}],
                    verification="test",
                )
            )
            await db.commit()
        try:
            yield Queue(sessions, gold_set.id)
        finally:
            async with sessions() as db:
                trials = select(Trial.id).where(Trial.vendor_id == VENDOR)
                await db.execute(delete(Score).where(Score.trial_id.in_(trials)))
                await db.execute(delete(LedgerEntry).where(LedgerEntry.vendor_id == VENDOR))
                await db.execute(delete(Trial).where(Trial.vendor_id == VENDOR))
                await db.execute(delete(Cassette).where(Cassette.vendor_id == VENDOR))
                await db.execute(delete(Run).where(Run.gold_set_id == gold_set.id))
                await db.execute(delete(Question).where(Question.gold_set_id == gold_set.id))
                await db.execute(delete(GoldSet).where(GoldSet.id == gold_set.id))
                await db.execute(delete(Vendor).where(Vendor.id == VENDOR))
                await db.commit()


async def test_three_workers_do_every_trial_exactly_once(queue):
    run_id = await queue.run(repeats=20)
    clients = [Client(before=lambda: asyncio.sleep(0.01)) for _ in range(3)]

    await asyncio.gather(*(queue.execute(run_id, client) for client in clients))

    assert sum(c.calls for c in clients) == 20  # no trial was called twice
    assert all(c.calls > 0 for c in clients)  # they really shared the work
    trials = await queue.trials(run_id)
    assert {(t.status, t.attempts) for t in trials} == {(TrialStatus.SUCCEEDED, 1)}
    assert all(t.lease_owner is None and t.finished_at is not None for t in trials)
    assert await queue.ledger() == [(1, LedgerState.SETTLED)] * 20
    scores = await queue.all(select(Score).join(Trial).where(Trial.run_id == run_id))
    assert len(scores) == 20
    assert await queue.status(run_id) == RunStatus.COMPLETED


async def test_claim_skips_a_locked_trial_instead_of_waiting(queue):
    run_id = await queue.run(repeats=2)
    async with queue.sessions() as a, queue.sessions() as b:
        await b.execute(text("SET LOCAL lock_timeout = '2s'"))  # waiting = a test failure
        await a.execute(
            update(Run).where(Run.id == run_id).values(status=RunStatus.RUNNING)
        )
        await a.commit()  # only the trial row is contended below, not the run's start
        first = await claim_trial(a, "a", run_id)  # not committed: row still locked
        second = await claim_trial(b, "b", run_id)
        assert first.trial_id != second.trial_id


async def test_late_result_of_a_lost_lease_is_rejected(queue):
    """Worker A freezes in the middle of its call. B takes the trial over and
    finishes it. Then A wakes up with its own answer: too late."""
    run_id = await queue.run(repeats=1)
    calling, wake_up = asyncio.Event(), asyncio.Event()

    async def freeze():
        calling.set()
        await wake_up.wait()

    zombie = Client(before=freeze, body=json.dumps({"results": []}))  # would score 0
    a = asyncio.create_task(queue.execute(run_id, zombie))
    await calling.wait()
    await queue.expire_leases()

    await queue.execute(run_id, Client())  # B: reclaims, calls, scores 1.0
    wake_up.set()
    await a

    [trial] = await queue.trials(run_id)
    assert (trial.status, trial.attempts) == (TrialStatus.SUCCEEDED, 2)
    # Two calls were made, so two credits are counted: A's as uncertain.
    assert await queue.ledger() == [(1, LedgerState.UNCERTAIN), (2, LedgerState.SETTLED)]
    [score] = await queue.all(select(Score).where(Score.trial_id == trial.id))
    assert score.f1 == 1.0  # B's answer, not the zombie's
    cassettes = await queue.all(select(Cassette).where(Cassette.vendor_id == VENDOR))
    assert [c.id for c in cassettes] == [trial.cassette_id]
    assert await queue.status(run_id) == RunStatus.COMPLETED


async def test_heartbeat_keeps_a_slow_trial(queue, monkeypatch):
    """During a slow call the lease runs out; the next beat must renew it, so
    another worker finds nothing to reclaim.

    The lease is moved into the past by hand instead of using a short one and
    waiting: the database clock can jump by seconds (WSL time sync)."""
    monkeypatch.setattr(queue_module, "HEARTBEAT_SECONDS", 0.05)
    run_id = await queue.run(repeats=1)
    calling, answer = asyncio.Event(), asyncio.Event()

    async def slow_call():
        calling.set()
        await answer.wait()

    worker = asyncio.create_task(queue.execute(run_id, Client(before=slow_call)))
    await calling.wait()
    await queue.expire_leases()
    await asyncio.sleep(1)  # many beats
    async with queue.sessions() as db:
        reclaimed = await reclaim_expired(db, run_id)
        await db.commit()
    answer.set()
    await worker

    assert reclaimed == 0
    assert [t.attempts for t in await queue.trials(run_id)] == [1]
    assert await queue.ledger() == [(1, LedgerState.SETTLED)]


async def test_a_trial_that_keeps_killing_workers_fails(queue):
    run_id = await queue.run(repeats=1)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        async with queue.sessions() as db:  # a worker claims, reserves, dies
            claim = await claim_trial(db, f"worker-{attempt}", run_id)
            assert claim.attempt == attempt
            await reserve_credit(db, VENDOR, claim.trial_id, claim.attempt)
            await db.commit()
        await queue.expire_leases()
        async with queue.sessions() as db:
            assert await reclaim_expired(db, run_id) == 1
            await db.commit()

    client = Client()
    await queue.execute(run_id, client)

    [trial] = await queue.trials(run_id)
    assert (trial.status, trial.error_kind) == (TrialStatus.FAILED, ErrorKind.INTERNAL)
    assert "attempt 3" in trial.error and "worker-3" in trial.error
    assert client.calls == 0  # no fourth attempt
    assert await queue.ledger() == [(n, LedgerState.UNCERTAIN) for n in (1, 2, 3)]
    assert await queue.status(run_id) == RunStatus.COMPLETED  # one bad trial, not a bad run


async def test_lease_lost_while_waiting_for_the_rate_limiter_makes_no_call(queue):
    """Laptop asleep during the wait: the trial is gone, so don't pay for it."""
    run_id = await queue.run(repeats=1)

    class SleepyLimiter(NoLimit):
        async def acquire(self, key, per_minute):
            await queue.expire_leases()
            async with queue.sessions() as db:
                await reclaim_expired(db, run_id)
                await db.commit()

    client = Client()
    async with queue.sessions() as db:
        assert await work_once(db, "sleepy", {VENDOR: client}, SleepyLimiter(), run_id)

    assert client.calls == 0
    [trial] = await queue.trials(run_id)
    assert trial.status == TrialStatus.PENDING


async def test_death_between_result_and_score_is_repaired(queue, monkeypatch):
    """The worker died after saving the last result, before scoring it and
    closing the run. Any worker that looks at the queue finishes the job."""
    run_id = await queue.run(repeats=1)

    async def die(db, trial_id):
        raise asyncio.CancelledError  # like a kill: no error handling runs

    with monkeypatch.context() as patch:
        patch.setattr(runner_module, "score_trial", die)
        with pytest.raises(asyncio.CancelledError):
            await queue.execute(run_id, Client())
    assert await queue.status(run_id) == RunStatus.RUNNING

    client = Client()
    await queue.execute(run_id, client)

    assert client.calls == 0  # the saved response is scored, not bought again
    scores = await queue.all(select(Score).join(Trial).where(Trial.run_id == run_id))
    assert [s.f1 for s in scores] == [1.0]
    assert await queue.status(run_id) == RunStatus.COMPLETED


async def test_bug_during_a_call_closes_the_trial_and_keeps_the_credit_counted(queue):
    run_id = await queue.run(repeats=2)

    async def bug():
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        await queue.execute(run_id, Client(before=bug))

    trials = await queue.trials(run_id)
    assert sorted(t.status for t in trials) == [TrialStatus.FAILED, TrialStatus.SKIPPED]
    assert await queue.ledger() == [(1, LedgerState.UNCERTAIN)]
    assert await queue.status(run_id) == RunStatus.FAILED


async def test_worker_without_the_api_key_spends_nothing(queue):
    run_id = await queue.run(repeats=2)
    async with queue.sessions() as db:
        await work_once(db, "keyless", {}, NoLimit(), run_id)

    [error] = await queue.all(select(Run.error).where(Run.id == run_id))
    assert error == f"This worker has no API key for: {VENDOR}"
    assert {t.status for t in await queue.trials(run_id)} == {TrialStatus.SKIPPED}
    assert await queue.ledger() == []


async def test_worker_survives_a_bug_and_goes_on(queue, monkeypatch):
    """work_once is replaced: a real run_worker takes trials from ANY run, which
    on a development database could be a real one."""
    steps = [RuntimeError("bug in run 1"), True, False, asyncio.CancelledError()]

    async def scripted(*args):
        step = steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    monkeypatch.setattr(runner_module, "work_once", scripted)
    async with queue.sessions() as db:
        with pytest.raises(asyncio.CancelledError):
            await run_worker(db, "w", {}, NoLimit(), asyncio.Event())
    assert steps == []


async def test_stop_finishes_the_current_trial_and_claims_no_other(queue, monkeypatch):
    """work_once is limited to this test's run (a real worker takes any run)."""
    run_id = await queue.run(repeats=3)
    stop = asyncio.Event()
    real = work_once

    async def only_this_run(db, worker_id, clients, limiter):
        return await real(db, worker_id, clients, limiter, run_id)

    async def stop_arrives():
        stop.set()  # SIGTERM in the middle of the vendor call

    monkeypatch.setattr(runner_module, "work_once", only_this_run)
    client = Client(before=stop_arrives)
    async with queue.sessions() as db:
        await run_worker(db, "w", {VENDOR: client}, NoLimit(), stop)

    assert client.calls == 1
    statuses = sorted(t.status for t in await queue.trials(run_id))
    assert statuses == [TrialStatus.PENDING, TrialStatus.PENDING, TrialStatus.SUCCEEDED]
    assert await queue.ledger() == [(1, LedgerState.SETTLED)]
    assert len(await queue.all(select(Score).join(Trial).where(Trial.run_id == run_id))) == 1


# ---------------------------------------------------------------------------
# Redis is optional with one worker
# ---------------------------------------------------------------------------

WITH_REDIS = get_settings().model_copy(update={"redis_url": REDIS_URL})
NO_REDIS = get_settings().model_copy(update={"redis_url": None})


async def test_without_redis_one_worker_stays_within_the_rate_limit(queue):
    run_id = await queue.run(repeats=8)  # vendor limit 60/min: 6 at once, then 1 per second
    async with queue.sessions() as db, open_limiter(NO_REDIS, db.bind) as limiter:
        start = time.monotonic()
        await queue.execute(run_id, Client(), limiter)

    assert isinstance(limiter, LocalRateLimiter)
    assert time.monotonic() - start >= 1.9
    assert {t.status for t in await queue.trials(run_id)} == {TrialStatus.SUCCEEDED}


async def test_several_workers_need_redis(queue):
    async with queue.sessions() as db:
        engine = db.bind
    async with open_limiter(NO_REDIS, engine):
        with pytest.raises(RunError, match="set REDIS_URL"):
            async with open_limiter(NO_REDIS, engine):
                pass
        with pytest.raises(RunError, match="without Redis is running"):
            async with open_limiter(WITH_REDIS, engine):
                pass
    # The lock is free again, and Redis workers share it.
    async with open_limiter(WITH_REDIS, engine) as a, open_limiter(WITH_REDIS, engine):
        assert isinstance(a, RateLimiter)
        with pytest.raises(RunError, match="set REDIS_URL"):
            async with open_limiter(NO_REDIS, engine):
                pass
