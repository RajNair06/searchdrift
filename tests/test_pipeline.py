"""pipeline.py: planning, estimating and creating live runs (no execution, no network).

Helpers come from test_runner.py: frozen gold sets with 2 questions, and
vendor rows with a controllable budget and cost.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update
from test_runner import _gold_set, _live_then_replay, _vendors

from searchdrift import pipeline
from searchdrift.enums import RunMode, RunStatus
from searchdrift.models import Run, Score, Trial
from searchdrift.pipeline import ConflictError, NotFoundError, RunRequest
from searchdrift.runner import create_run


async def test_estimate_counts_calls_credits_and_usd(db):
    await _vendors(db, "tavily", usd_per_call="0.008")
    await _vendors(db, "firecrawl", credits_per_call=2, usd_per_call="0.01", credits_left=5)
    gold_set = await _gold_set(db, 77801)  # 2 questions
    request = RunRequest(goldset=77801, vendors=["tavily", "firecrawl"], repeats=2)

    _, config = await pipeline.plan_live_run(db, request)
    estimate = await pipeline.estimate_run(db, gold_set, config)

    tavily, firecrawl = estimate.vendors
    assert (tavily.calls, tavily.credits, tavily.usd) == (4, 4, Decimal("0.032"))
    assert (firecrawl.calls, firecrawl.credits, firecrawl.usd) == (4, 8, Decimal("0.04"))
    assert estimate.total_usd == Decimal("0.072")  # dollars add up; credits wouldn't
    assert estimate.over_budget == ["firecrawl"]  # 8 credits needed, 5 left


async def test_plan_needs_a_frozen_gold_set(db):
    await _gold_set(db, 77802, frozen=False)
    with pytest.raises(NotFoundError, match="v77802"):
        await pipeline.plan_live_run(db, RunRequest(goldset=77802))


async def test_create_live_run_refuses_above_max_usd(db):
    await _vendors(db, "tavily", usd_per_call="0.01")
    await _gold_set(db, 77803)  # 2 calls → $0.02
    request = RunRequest(goldset=77803, vendors=["tavily"])

    with pytest.raises(ConflictError, match="above max_usd"):
        await pipeline.create_live_run(db, request, max_usd=Decimal("0.019"))

    run, created = await pipeline.create_live_run(db, request, max_usd=Decimal("0.02"))
    assert created and run.status == "pending"


async def _trials(db, run_id) -> int:
    return await db.scalar(select(func.count()).select_from(Trial).where(Trial.run_id == run_id))


async def test_same_idempotency_key_returns_the_same_run(db):
    await _vendors(db, "tavily")
    await _gold_set(db, 77804)
    request = RunRequest(goldset=77804, vendors=["tavily"])

    first, created_1 = await pipeline.create_live_run(db, request, idempotency_key="key-77804")
    again, created_2 = await pipeline.create_live_run(db, request, idempotency_key="key-77804")

    assert (created_1, created_2) == (True, False)
    assert again.id == first.id
    assert await _trials(db, first.id) == 2  # not 4: no second set of trials


async def test_same_key_different_request_is_a_conflict(db):
    await _vendors(db, "tavily")
    await _gold_set(db, 77805)
    await pipeline.create_live_run(
        db, RunRequest(goldset=77805, vendors=["tavily"]), idempotency_key="key-77805"
    )

    with pytest.raises(ConflictError, match="different request"):
        await pipeline.create_live_run(
            db,
            RunRequest(goldset=77805, vendors=["tavily"], repeats=2),
            idempotency_key="key-77805",
        )


async def test_race_on_the_same_key_is_settled_by_the_unique_constraint(db, monkeypatch):
    """Two requests both pass the "does this key exist?" check before either
    inserts. Simulated: the other request's run is inserted, and our fast-path
    lookup is made to miss it once. The UNIQUE constraint must stop the second
    insert, and we must return the existing run, not a 500."""
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77806)
    request = RunRequest(goldset=77806, vendors=["tavily"])
    _, config = await pipeline.plan_live_run(db, request)
    winner = await create_run(db, gold_set.id, config, idempotency_key="key-77806")

    real_lookup = pipeline._run_by_key
    calls = []

    async def miss_once(db, key):
        calls.append(key)
        return None if len(calls) == 1 else await real_lookup(db, key)

    monkeypatch.setattr(pipeline, "_run_by_key", miss_once)

    run, created = await pipeline.create_live_run(db, request, idempotency_key="key-77806")

    assert (run.id, created) == (winner.id, False)
    assert len(calls) == 2  # the fast path missed; the re-read after IntegrityError found it
    runs = await db.scalar(
        select(func.count()).select_from(Run).where(Run.idempotency_key == "key-77806")
    )
    assert runs == 1


async def test_get_run_unknown_is_not_found(db):
    import uuid

    with pytest.raises(NotFoundError):
        await pipeline.get_run(db, uuid.uuid4())


async def test_list_runs_newest_first_with_counts_and_filters(db):
    live, replay = await _live_then_replay(db, 77820)
    # One test = one transaction = one now(): set the times apart by hand, in
    # the future so that real runs in the dev database can't come first.
    live.created_at = datetime.now(UTC) + timedelta(days=1)
    replay.created_at = datetime.now(UTC) + timedelta(days=2)
    await db.flush()
    in_live = Score.trial_id.in_(select(Trial.id).where(Trial.run_id == live.id))
    old = {"reciprocal_rank": None, "ndcg_at_5": None, "context_chars": None}
    await db.execute(update(Score).where(in_live).values(chars_to_answer=None, **old))

    first, second = await pipeline.list_runs(db, limit=2)

    assert (first.id, second.id) == (replay.id, live.id)
    assert (first.mode, first.replay_from_run_id) == (RunMode.REPLAY, live.id)
    assert (second.mode, second.replay_from_run_id) == (RunMode.LIVE, None)
    assert (second.trials, second.succeeded) == (4, 3)  # one Exa 500; scores don't multiply rows
    assert (first.needs_replay, second.needs_replay) == (False, True)
    assert second.vendors == ["tavily", "exa"] and second.gold_set_version == 77820

    [only_live] = await pipeline.list_runs(db, limit=1, mode=RunMode.LIVE)
    assert only_live.id == live.id
    pending = await pipeline.list_runs(db, limit=100, status=RunStatus.PENDING)
    assert not {live.id, replay.id} & {r.id for r in pending}
