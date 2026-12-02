"""Tier-1 runner: create a Run with all its Trials, then execute and score them.

Rules: docs/entities/Run.md, Trial.md, Score.md §6.

Two entry points, two transaction styles:
- create_run():  validates, inserts the Run + all Trials. The CALLER commits,
  so the run and its trials appear together or not at all (Run.md §8).
- execute_run(): the runner loop. It COMMITS ITSELF, per trial, so a
  crash at trial 301 keeps trials 1-300 (Trial.md §2).

One live trial = three short transactions, never one held across the network:
  T1  claim the trial + reserve a credit (vendor row locked)  → commit
      wait for a rate-limit token (Redis), then the HTTP call  (NO transaction)
  T2  record cassette + settle the credit + final status       → commit
  T3  score                                                    → commit
A replay trial is T1+T2 in one transaction (no ledger, no network), then T3.
"""

import json
import subprocess
import uuid
from collections import Counter
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Row, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.cassette import ExecuteResult, execute_trial
from searchdrift.client import VendorClient
from searchdrift.config import Settings
from searchdrift.enums import ErrorKind, GoldSetStatus, RunMode, RunStatus, TrialStatus
from searchdrift.ledger import (
    BudgetExceededError,
    VendorDisabledError,
    credits_used,
    reserve_credit,
    settle_credit,
    settlement_state,
)
from searchdrift.models import GoldSet, Question, Run, Trial, Vendor
from searchdrift.ratelimit import RateLimiter
from searchdrift.score_store import score_trial
from searchdrift.vendors import get_adapter
from searchdrift.vendors.types import VendorAdapter

# Exceptions a parser raises on a response shape it doesn't understand
# (a missing key, a null where a list was expected, invalid JSON).
PARSE_ERRORS = (KeyError, TypeError, ValueError, AttributeError)


async def apply_vendor_settings(db: AsyncSession, settings: Settings) -> dict[str, dict]:
    """Copy each vendor's operator settings (.env) into its vendor row:
    rate limit, budget cap and budget period.

    .env is where the OPERATOR sets these (they depend on their plan); the
    vendor row is the copy every worker reads before each call, so all
    workers share one value, read under the same lock as the ledger count.
    Call this before a live run; the caller commits. A vendor with no
    settings keeps the values already in its row. Returns what was applied.
    """
    applied = {}
    for vendor in await db.scalars(select(Vendor)):
        values = settings.vendor_settings(vendor.id)
        if values is not None:
            for column, value in values.items():
                setattr(vendor, column, value)
            applied[vendor.id] = values
    return applied


class RunError(Exception):
    """A run can't be created or executed (bad config, wrong state)."""


class _RunAborted(Exception):
    """An expected run-level stop (budget used up, kill switch). Not a bug:
    execute_run records it on the run and returns instead of re-raising."""


class RunConfig(BaseModel):
    """Run.config, validated (Run.md §6). Stored as JSONB on the Run."""

    model_config = ConfigDict(extra="forbid")  # a typo'd setting is an error, not ignored

    medium: Literal["none"] = "none"  # Tier 1; "agent" arrives in week 4
    mode: RunMode
    replay_from_run_id: uuid.UUID | None = None
    vendors: list[str] = Field(min_length=1)
    # ≤ 10: Serper and Firecrawl charge 1 / 2 credits only up to 10 results.
    k: int = Field(default=5, ge=1, le=10)
    repeats: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _check(self) -> "RunConfig":
        if (self.mode is RunMode.REPLAY) != (self.replay_from_run_id is not None):
            raise ValueError("replay_from_run_id is required for replay, forbidden for live")
        if len(set(self.vendors)) != len(self.vendors):
            raise ValueError("vendors must not repeat")
        return self


def get_code_version() -> str:
    """The git SHA of the code that runs, plus "-dirty" for uncommitted changes.

    Adapters and the scorer are code: a different SHA means a different
    instrument (Run.md §5). "-dirty" stops a run from claiming a SHA whose
    code it didn't actually run.
    """
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return f"{sha}-dirty" if dirty else sha


# ---------------------------------------------------------------------------
# create_run
# ---------------------------------------------------------------------------


async def create_run(
    db: AsyncSession,
    gold_set_id: uuid.UUID,
    config: RunConfig,
    code_version: str | None = None,
) -> Run:
    """Validate, then insert one pending Run and ALL its Trials (Run.md §8).

    One trial per question × vendor × repeat, repeat_index 1..repeats.
    The caller commits.

    Raises:
        RunError: gold set missing or not frozen, vendor unknown/disabled/
            without adapter, replay source run missing, live run that needs
            more credits than a vendor has left.
    """
    gold_set = await db.get(GoldSet, gold_set_id)
    if gold_set is None:
        raise RunError(f"GoldSet {gold_set_id} not found")
    # `!=`, not `is not`: an object created in this session keeps the plain
    # str it was given; only values loaded from the DB become enum members.
    if gold_set.status != GoldSetStatus.FROZEN:
        # Runs on a draft would measure an exam that can still change.
        raise RunError(f"GoldSet v{gold_set.version} is not frozen")

    vendors = {
        v.id: v for v in (await db.scalars(select(Vendor).where(Vendor.id.in_(config.vendors))))
    }
    for vendor_id in config.vendors:
        vendor = vendors.get(vendor_id)
        if vendor is None:
            raise RunError(f"Vendor {vendor_id!r} not found")
        if not vendor.enabled:
            raise RunError(f"Vendor {vendor_id!r} is disabled")
        try:
            get_adapter(vendor_id)
        except KeyError as exc:
            raise RunError(f"Vendor {vendor_id!r} has no adapter") from exc

    if config.replay_from_run_id is not None:
        if await db.get(Run, config.replay_from_run_id) is None:
            raise RunError(f"Replay source run {config.replay_from_run_id} not found")

    question_ids = (
        await db.scalars(
            select(Question.id).where(Question.gold_set_id == gold_set_id).order_by(Question.key)
        )
    ).all()

    if config.mode is RunMode.LIVE:
        # Fail fast instead of running out halfway (Run.md §8 step 4). Only a
        # pre-check: two runs created together can both pass it. The real
        # guarantee is reserve_credit, under a lock, before every call.
        needed = len(question_ids) * config.repeats
        for vendor_id in config.vendors:
            vendor = vendors[vendor_id]
            left = vendor.budget_calls - await credits_used(db, vendor)
            if needed > left:
                raise RunError(
                    f"Vendor {vendor_id!r} needs {needed} calls but has {left} left "
                    f"(budget {vendor.budget_calls}, {vendor.budget_period})"
                )

    run = Run(
        gold_set_id=gold_set_id,
        config=config.model_dump(mode="json"),  # mode="json": UUID → str for JSONB
        code_version=code_version or get_code_version(),
    )
    db.add(run)
    await db.flush()  # run.id is needed by the trials

    # SQLAlchemy batches these into a few multi-row INSERTs, not one per trial.
    db.add_all(
        Trial(run_id=run.id, question_id=qid, vendor_id=vendor_id, repeat_index=repeat)
        for qid in question_ids
        for vendor_id in config.vendors
        for repeat in range(1, config.repeats + 1)
    )
    await db.flush()
    return run


# ---------------------------------------------------------------------------
# execute_run
# ---------------------------------------------------------------------------


async def execute_run(
    db: AsyncSession,
    run_id: uuid.UUID,
    clients: Mapping[str, VendorClient] | None = None,
    limiter: RateLimiter | None = None,
) -> Counter[TrialStatus]:
    """Execute and score every pending trial of a run. Returns trial counts by status.

    `clients` (live mode only): one open VendorClient per vendor of the run.
    The caller owns their lifetime (see client.open_vendor_clients), so a
    long-lived worker can reuse warm connections across many runs.
    `limiter` (live mode only): the shared Redis rate limiter. Every live call
    waits for a token from its vendor's bucket first.

    Outcomes:
    - A failed TRIAL (timeout, replay miss, parse error) is recorded and the
      loop goes on: the run still completes (Run.md §7).
    - Budget used up / vendor disabled (checked before every live call): the
      run is marked failed, unfinished trials skipped, and this returns normally.
    - An unexpected exception (our bug): same marking, then re-raised.

    Raises:
        RunError: the run doesn't exist, isn't pending, or a live run is
            missing a client for one of its vendors or the rate limiter.
    """
    run = await db.get(Run, run_id)
    if run is None:
        raise RunError(f"Run {run_id} not found")
    config = RunConfig.model_validate(run.config)
    live = config.mode is RunMode.LIVE
    if live:
        missing = [v for v in config.vendors if v not in (clients or {})]
        if missing:
            # Checked before the run is claimed: nothing changes on failure.
            raise RunError(f"Live run needs a client for: {', '.join(missing)}")
        if limiter is None:
            raise RunError("Live run needs a rate limiter")
        try:
            await limiter.ping()
        except Exception as exc:
            raise RunError(f"Rate limiter unreachable: {exc}") from exc

    # Guarded update: pending → running only if nobody started it already.
    claimed = await db.execute(
        update(Run)
        .where(Run.id == run_id, Run.status == RunStatus.PENDING)
        .values(status=RunStatus.RUNNING, started_at=func.now())
    )
    if claimed.rowcount != 1:
        raise RunError(f"Run {run_id} is not pending (status: {run.status})")
    await db.commit()

    # Everything the loop needs, in ONE query (no per-trial SELECT for the text).
    work = (
        await db.execute(
            select(Trial.id, Trial.vendor_id, Trial.repeat_index, Question.text)
            .join(Question, Question.id == Trial.question_id)
            .where(Trial.run_id == run_id, Trial.status == TrialStatus.PENDING)
            .order_by(Question.key, Trial.vendor_id, Trial.repeat_index)
        )
    ).all()

    try:
        for item in work:
            client = clients[item.vendor_id] if live else None
            await _run_trial(db, item, config, client, limiter)
    except _RunAborted as exc:
        await db.rollback()  # undo the claim of the trial that couldn't reserve
        await _fail_run(db, run_id, str(exc))
        await db.commit()
        return await trial_counts(db, run_id)
    except Exception as exc:
        await db.rollback()  # drop the uncommitted part of the current trial
        await _fail_run(db, run_id, f"{type(exc).__name__}: {exc}")
        await db.commit()
        raise

    await db.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(status=RunStatus.COMPLETED, finished_at=func.now())
    )
    await db.commit()
    return await trial_counts(db, run_id)


async def _run_trial(
    db: AsyncSession,
    item: Row,
    config: RunConfig,
    client: VendorClient | None,
    limiter: RateLimiter | None,
) -> None:
    """One trial: claim (+ reserve) → call → record (+ settle) → score.

    Commits itself (see the module docstring for the transaction layout).
    """
    live = client is not None

    # Claim: pending → running, guarded. The UPDATE also row-locks the trial
    # until commit, so a second runner would wait, then update 0 rows.
    claimed = await db.execute(
        update(Trial)
        .where(Trial.id == item.id, Trial.status == TrialStatus.PENDING)
        .values(status=TrialStatus.RUNNING)
    )
    if claimed.rowcount != 1:
        await db.commit()
        return  # someone else owns it

    if live:
        try:
            # Locks the vendor row and reads enabled + budget NOW, so a kill
            # switch or budget change made mid-run applies to this very call.
            await reserve_credit(db, item.vendor_id, item.id)
        except (BudgetExceededError, VendorDisabledError) as exc:
            raise _RunAborted(str(exc)) from exc
        # reserve_credit just re-read the vendor row, so this is fresh too.
        per_minute = (await db.get(Vendor, item.vendor_id)).rate_limit_per_min
        # T1 ends: the reservation is on the books BEFORE the call (a crash
        # during the call leaves it counted), and the vendor lock is released
        # so other runners can reserve while we wait on the network.
        await db.commit()
        # Shared across all workers; may sleep (Firecrawl: 1 call / 7.5 s).
        await limiter.acquire(item.vendor_id, per_minute)

    adapter = get_adapter(item.vendor_id)
    # Live: the HTTP call inside runs with no transaction open. The first DB
    # write after it (recording the cassette) begins T2.
    result = await execute_trial(
        db=db,
        adapter=adapter,
        question_text=item.text,
        vendor_id=item.vendor_id,
        repeat_index=item.repeat_index,
        k=config.k,
        client=client,
        replay_from_run_id=config.replay_from_run_id,
    )
    status, error_kind, error = _outcome(adapter, result)

    if live:
        await settle_credit(db, item.id, settlement_state(result))

    await db.execute(
        update(Trial)
        .where(Trial.id == item.id)
        .values(
            status=status,
            # Kept on failures too (e.g. a 500 body): the evidence of what happened.
            cassette_id=result.cassette.id if result.cassette else None,
            error_kind=error_kind,
            error=error,
        )
    )
    # T2 ends: the outcome, the (paid) response and the settled credit are
    # durable together, before scoring. A scorer bug can then never lose a
    # response we paid for; a missing score can be recomputed (score_run).
    await db.commit()

    if status is TrialStatus.SUCCEEDED:
        await score_trial(db, item.id)
        await db.commit()  # T3


def _outcome(
    adapter: VendorAdapter, result: ExecuteResult
) -> tuple[TrialStatus, ErrorKind | None, str | None]:
    """Decide the trial's final status from the gate's result.

    "Succeeded" means a response that PARSES (Trial.md §3). Checking the parse
    here turns an unreadable response into a parse_error on this one trial,
    instead of an exception that would fail the whole run.
    """
    if result.error_kind is not None:
        return TrialStatus.FAILED, result.error_kind, result.error
    try:
        adapter.parse_response(json.loads(result.cassette.response_body))
    except PARSE_ERRORS as exc:
        return TrialStatus.FAILED, ErrorKind.PARSE_ERROR, f"{type(exc).__name__}: {exc}"
    return TrialStatus.SUCCEEDED, None, None


async def _fail_run(db: AsyncSession, run_id: uuid.UUID, error: str) -> None:
    """Run-level failure: run → failed; unfinished trials → skipped (Trial.md §5)."""
    await db.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(status=RunStatus.FAILED, error=error, finished_at=func.now())
    )
    await db.execute(
        update(Trial)
        .where(Trial.run_id == run_id, Trial.status == TrialStatus.PENDING)
        .values(status=TrialStatus.SKIPPED)
    )


async def trial_counts(db: AsyncSession, run_id: uuid.UUID) -> Counter[TrialStatus]:
    """How many trials of the run are in each status (one GROUP BY query)."""
    rows = await db.execute(
        select(Trial.status, func.count()).where(Trial.run_id == run_id).group_by(Trial.status)
    )
    return Counter(dict(rows.all()))


# ---------------------------------------------------------------------------
# replay_run
# ---------------------------------------------------------------------------


async def replay_run(db: AsyncSession, source_run_id: uuid.UUID) -> Run:
    """Create AND execute a replay of a run; return the new (finished) run.

    The replay copies the source's gold set, vendors, k and repeats, so its
    trials pair 1:1 with the source's (report.compare_scores relies on that).
    The source may itself be a replay: its trials point at the same
    cassettes, so replaying it serves the same recorded responses.
    Zero network, zero credits. Commits (execute_run commits per trial).

    Use it to: prove replay is exact, or re-grade a run after a parser or
    scorer fix (the source's scores are never edited; Score.md).
    """
    source = await db.get(Run, source_run_id)
    if source is None:
        raise RunError(f"Run {source_run_id} not found")
    config = RunConfig.model_validate(source.config)
    replay = await create_run(
        db,
        source.gold_set_id,
        RunConfig(
            mode=RunMode.REPLAY,
            replay_from_run_id=source.id,
            vendors=config.vendors,
            k=config.k,
            repeats=config.repeats,
        ),
    )
    await db.commit()  # the run exists before execution starts (like the scripts)
    await execute_run(db, replay.id)
    await db.refresh(replay)  # status/finished_at were set by execute_run
    return replay
