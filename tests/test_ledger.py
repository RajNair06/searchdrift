"""Tests for the credit ledger.

Tests budget checking, reservation, and settlement.

Why each test uses a unique vendor_id:
    The `db` fixture rolls back via savepoint, so most test data never persists.
    But the concurrent test uses separate sessions that commit to the real
    database. Unique vendor IDs prevent collisions between tests.
"""

import asyncio
import uuid

import pytest

from searchdrift.ledger import (
    BudgetExceededError,
    VendorDisabledError,
    credits_used,
    reserve_credit,
    settle_credit,
)
from searchdrift.models import GoldSet, LedgerEntry, Question, Run, Trial, Vendor


async def _create_vendor(db, vendor_id, budget=10, period="monthly", credits_per_call=1):
    """Create a test vendor. Call once per test."""
    vendor = Vendor(
        id=vendor_id,
        enabled=True,
        credits_per_call=credits_per_call,
        budget_credits=budget,
        budget_period=period,
    )
    db.add(vendor)
    await db.flush()
    return vendor


async def _create_trial(db, vendor_id, gold_set_version, question_key, index=1):
    """Create a trial with its required FK chain (GoldSet → Question → Run).

    Why separate from vendor creation:
        Tests that need multiple trials under the same vendor (e.g., budget
        tests) create the vendor once, then create several trials. Each trial
        needs its own GoldSet/Question/Run to satisfy the unique constraints.
    """
    gold_set = GoldSet(
        version=gold_set_version,
        description=f"test gold set for {question_key}",
        status="draft",
    )
    db.add(gold_set)
    await db.flush()

    question = Question(
        gold_set_id=gold_set.id,
        key=question_key,
        text="test question",
        scoring_unit="entities",
        gold={"entities": ["test"]},
        verification="test verification",
    )
    db.add(question)
    await db.flush()

    run = Run(
        gold_set_id=gold_set.id,
        config={"k": 5, "repeats": 1},
        code_version="test",
    )
    db.add(run)
    await db.flush()

    trial = Trial(
        run_id=run.id,
        question_id=question.id,
        vendor_id=vendor_id,
        repeat_index=1,
    )
    db.add(trial)
    await db.flush()

    return trial


# ---------------------------------------------------------------------------
# Reserve credit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reserve_credit_success(db):
    """reserve_credit creates a reserved entry when under budget."""
    vendor_id = "test-reserve-ok"
    await _create_vendor(db, vendor_id, budget=10)
    trial = await _create_trial(db, vendor_id, gold_set_version=90001, question_key="q1")

    entry = await reserve_credit(db, vendor_id, trial.id)

    assert entry.vendor_id == vendor_id
    assert entry.trial_id == trial.id
    assert entry.state == "reserved"
    assert entry.resolved_at is None


@pytest.mark.asyncio
async def test_reserve_credit_vendor_disabled(db):
    """Kill switch: a disabled vendor gets no reservation, so no live call."""
    vendor_id = "test-reserve-disabled"
    vendor = await _create_vendor(db, vendor_id, budget=10)
    trial = await _create_trial(db, vendor_id, gold_set_version=90101, question_key="q1")
    vendor.enabled = False
    await db.flush()

    with pytest.raises(VendorDisabledError):
        await reserve_credit(db, vendor_id, trial.id)


@pytest.mark.asyncio
async def test_settle_credit_rejects_reserved(db):
    """Settling means choosing a FINAL state; 'reserved' isn't one."""
    vendor_id = "test-settle-reserved"
    await _create_vendor(db, vendor_id)
    trial = await _create_trial(db, vendor_id, gold_set_version=90102, question_key="q1")
    await reserve_credit(db, vendor_id, trial.id)

    with pytest.raises(ValueError, match="final state"):
        await settle_credit(db, trial.id, "reserved")


@pytest.mark.asyncio
async def test_reserve_credit_at_budget(db):
    """reserve_credit raises BudgetExceededError when at budget."""
    vendor_id = "test-reserve-full"
    await _create_vendor(db, vendor_id, budget=2)

    # Reserve 2 credits (fills the budget)
    trial1 = await _create_trial(db, vendor_id, gold_set_version=90010, question_key="q1")
    await reserve_credit(db, vendor_id, trial1.id)

    trial2 = await _create_trial(db, vendor_id, gold_set_version=90011, question_key="q2")
    await reserve_credit(db, vendor_id, trial2.id)

    # Third reservation should fail (budget is 2, already reserved 2)
    trial3 = await _create_trial(db, vendor_id, gold_set_version=90012, question_key="q3")

    with pytest.raises(BudgetExceededError) as exc_info:
        await reserve_credit(db, vendor_id, trial3.id)

    assert "2/2" in str(exc_info.value)


@pytest.mark.asyncio
async def test_two_credit_vendor_reserves_two_per_call(db):
    """Firecrawl-style pricing: each call reserves credits_per_call, and the
    budget check refuses a call whose credits don't fit (3 left, 2 needed: ok;
    1 left, 2 needed: refused, even though 1 > 0)."""
    vendor_id = "test-two-credit"
    vendor = await _create_vendor(db, vendor_id, budget=5, credits_per_call=2)

    for i in range(2):
        trial = await _create_trial(db, vendor_id, gold_set_version=90030 + i, question_key="q")
        entry = await reserve_credit(db, vendor_id, trial.id)
        assert entry.credits == 2
    assert await credits_used(db, vendor) == 4

    trial = await _create_trial(db, vendor_id, gold_set_version=90032, question_key="q")
    with pytest.raises(BudgetExceededError, match="4/5 credits used, a call needs 2"):
        await reserve_credit(db, vendor_id, trial.id)


@pytest.mark.asyncio
async def test_price_change_does_not_rewrite_past_reservations(db):
    """The entry stores the credits it reserved: raising the vendor's price
    later doesn't change what was already spent."""
    vendor_id = "test-price-change"
    vendor = await _create_vendor(db, vendor_id, budget=100, credits_per_call=1)
    trial = await _create_trial(db, vendor_id, gold_set_version=90040, question_key="q")
    await reserve_credit(db, vendor_id, trial.id)

    vendor.credits_per_call = 3
    await db.flush()

    assert await credits_used(db, vendor) == 1


@pytest.mark.asyncio
async def test_reserve_credit_total_period(db):
    """reserve_credit counts all entries for 'total' budget period."""
    vendor_id = "test-reserve-total"
    await _create_vendor(db, vendor_id, budget=2, period="total")

    trial1 = await _create_trial(db, vendor_id, gold_set_version=90020, question_key="q1")
    await reserve_credit(db, vendor_id, trial1.id)

    trial2 = await _create_trial(db, vendor_id, gold_set_version=90021, question_key="q2")
    await reserve_credit(db, vendor_id, trial2.id)

    # Third reservation should fail
    trial3 = await _create_trial(db, vendor_id, gold_set_version=90022, question_key="q3")

    with pytest.raises(BudgetExceededError):
        await reserve_credit(db, vendor_id, trial3.id)


@pytest.mark.asyncio
async def test_reserve_vendor_not_found(db):
    """reserve_credit raises ValueError for unknown vendor.

    Why we create the trial first:
        Trial has a FK to vendors, so we can't create a trial that references
        a non-existent vendor. Instead, we create a valid trial for one vendor,
        then try to reserve against a DIFFERENT (non-existent) vendor.
    """
    vendor_id = "test-real-vendor"
    await _create_vendor(db, vendor_id)
    trial = await _create_trial(db, vendor_id, gold_set_version=90030, question_key="q1")

    with pytest.raises(ValueError) as exc_info:
        await reserve_credit(db, "nonexistent-vendor", trial.id)

    assert "not found" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Settle credit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settle_credit_settled(db):
    """settle_credit updates state to 'settled' and sets resolved_at."""
    vendor_id = "test-settle-ok"
    await _create_vendor(db, vendor_id, budget=10)
    trial = await _create_trial(db, vendor_id, gold_set_version=90040, question_key="q1")

    await reserve_credit(db, vendor_id, trial.id)

    updated = await settle_credit(db, trial.id, "settled")
    assert updated.state == "settled"
    assert updated.resolved_at is not None


@pytest.mark.asyncio
async def test_settle_credit_uncertain(db):
    """settle_credit updates state to 'uncertain' on timeout."""
    vendor_id = "test-settle-uncertain"
    await _create_vendor(db, vendor_id, budget=10)
    trial = await _create_trial(db, vendor_id, gold_set_version=90041, question_key="q1")

    await reserve_credit(db, vendor_id, trial.id)

    updated = await settle_credit(db, trial.id, "uncertain")
    assert updated.state == "uncertain"
    assert updated.resolved_at is not None


@pytest.mark.asyncio
async def test_settle_credit_released(db):
    """settle_credit updates state to 'released' when call was skipped."""
    vendor_id = "test-settle-released"
    await _create_vendor(db, vendor_id, budget=10)
    trial = await _create_trial(db, vendor_id, gold_set_version=90042, question_key="q1")

    await reserve_credit(db, vendor_id, trial.id)

    updated = await settle_credit(db, trial.id, "released")
    assert updated.state == "released"
    assert updated.resolved_at is not None


@pytest.mark.asyncio
async def test_settle_credit_nonexistent(db):
    """settle_credit raises ValueError when no reservation exists."""
    with pytest.raises(ValueError) as exc_info:
        await settle_credit(db, uuid.uuid4(), "settled")

    assert "No ledger entry found" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Budget accounting tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settled_counts_as_spent(db):
    """A settled entry still counts against the budget."""
    vendor_id = "test-settled-spent"
    await _create_vendor(db, vendor_id, budget=1)

    trial1 = await _create_trial(db, vendor_id, gold_set_version=90050, question_key="q1")
    await reserve_credit(db, vendor_id, trial1.id)
    await settle_credit(db, trial1.id, "settled")

    # Second reservation should fail (budget is 1, already spent 1)
    trial2 = await _create_trial(db, vendor_id, gold_set_version=90051, question_key="q2")
    with pytest.raises(BudgetExceededError):
        await reserve_credit(db, vendor_id, trial2.id)


@pytest.mark.asyncio
async def test_released_does_not_count(db):
    """A released entry does NOT count against the budget."""
    vendor_id = "test-released-free"
    await _create_vendor(db, vendor_id, budget=1)

    trial1 = await _create_trial(db, vendor_id, gold_set_version=90060, question_key="q1")
    await reserve_credit(db, vendor_id, trial1.id)
    await settle_credit(db, trial1.id, "released")

    # Second reservation should succeed (released doesn't count)
    trial2 = await _create_trial(db, vendor_id, gold_set_version=90061, question_key="q2")
    entry2 = await reserve_credit(db, vendor_id, trial2.id)
    assert entry2.state == "reserved"


# ---------------------------------------------------------------------------
# Concurrency test (the week 2 deliverable)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_budget_check():
    """50 parallel reservations against budget of 10: exactly 10 succeed.

    This is the week 2 deliverable: the FOR UPDATE lock prevents race
    conditions. Without it, all 50 could pass the budget check.

    Why this test doesn't use the `db` fixture:
        The `db` fixture wraps everything in a savepoint for rollback.
        But concurrent sessions can't see savepoint data — they need
        committed rows. So this test manages its own setup and cleanup.

    Why separate sessions for each reservation:
        FOR UPDATE locks within the same transaction don't block each other.
        We need separate database sessions (each with their own transaction)
        to properly test the lock serialization.
    """
    from sqlalchemy import delete

    from searchdrift.api.app import app, lifespan

    # Enter the lifespan to get access to app.state.sessionmaker
    async with lifespan(app):
        sessionmaker = app.state.sessionmaker
        vendor_id = "test-concurrent"

    # Setup: create vendor and 50 trials in a separate session (commits)
    trial_ids = []
    async with sessionmaker() as setup_session:
        vendor = Vendor(
            id=vendor_id,
            enabled=True,
            credits_per_call=1,
            budget_credits=10,
            budget_period="monthly",
        )
        setup_session.add(vendor)
        await setup_session.flush()

        gold_set = GoldSet(
            version=99999, description="concurrent test", status="draft"
        )
        setup_session.add(gold_set)
        await setup_session.flush()

        for i in range(50):
            question = Question(
                gold_set_id=gold_set.id,
                key=f"concurrent-q-{i}",
                text="test question",
                scoring_unit="entities",
                gold={"entities": ["test"]},
                verification="test",
            )
            setup_session.add(question)
            await setup_session.flush()

            run = Run(
                gold_set_id=gold_set.id,
                config={"k": 5, "repeats": 1},
                code_version="test",
            )
            setup_session.add(run)
            await setup_session.flush()

            trial = Trial(
                run_id=run.id,
                question_id=question.id,
                vendor_id=vendor_id,
                repeat_index=1,
            )
            setup_session.add(trial)
            await setup_session.flush()
            trial_ids.append(trial.id)

        await setup_session.commit()

    try:
        # Try to reserve all 50 in parallel, each in its own session
        async def try_reserve(trial_id):
            async with sessionmaker() as session:
                try:
                    await reserve_credit(session, vendor_id, trial_id)
                    await session.commit()
                    return "success"
                except BudgetExceededError:
                    await session.rollback()
                    return "exceeded"

        results = await asyncio.gather(*[try_reserve(tid) for tid in trial_ids])

        # Exactly 10 should succeed, 40 should exceed
        successes = results.count("success")
        exceeded = results.count("exceeded")

        # Assert before cleanup
        assert successes == 10, f"Expected 10 successes, got {successes}"
        assert exceeded == 40, f"Expected 40 exceeded, got {exceeded}"
    finally:
        # Cleanup: delete test data (order matters due to FK constraints)
        async with sessionmaker() as cleanup_session:
            await cleanup_session.execute(
                delete(LedgerEntry).where(LedgerEntry.vendor_id == vendor_id)
            )
            await cleanup_session.execute(
                delete(Trial).where(Trial.vendor_id == vendor_id)
            )
            # Delete runs and questions for this gold_set
            await cleanup_session.execute(
                delete(Run).where(Run.gold_set_id == gold_set.id)
            )
            await cleanup_session.execute(
                delete(Question).where(Question.gold_set_id == gold_set.id)
            )
            await cleanup_session.execute(
                delete(GoldSet).where(GoldSet.id == gold_set.id)
            )
            await cleanup_session.execute(
                delete(Vendor).where(Vendor.id == vendor_id)
            )
            await cleanup_session.commit()
