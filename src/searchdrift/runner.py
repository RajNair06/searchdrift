"""Tier-1 runner: create a Run with all its Trials, then execute and score them.

Rules: docs/entities/Run.md, Trial.md, Score.md §6.

- create_run():  validates, inserts the Run + all Trials. The CALLER commits,
  so the run and its trials appear together or not at all (Run.md §8).
- work_once():   claim ONE trial from the queue, execute it, score it. Commits
  itself, so a crash loses at most the trial in progress.
- execute_run(): work_once() until one run is finished (`run execute`).
- run_worker():  work_once() forever, on any open run (`searchdrift worker`).

Any number of processes may do this at the same time, on the same run.

One live trial = three short transactions, never one held across the network:
  T1  claim the trial + reserve a credit (vendor row locked)  → commit
      wait for a rate-limit token (Redis), then the HTTP call  (NO transaction;
      a heartbeat renews the lease meanwhile)
  T2  record cassette + final status (if the lease is still ours) + settle → commit
  T3  score                                                    → commit
A replay trial skips the ledger, the limiter and the network.
"""

import asyncio
import contextlib
import json
import logging
import os
import socket
import subprocess
import uuid
from collections import Counter
from collections.abc import Mapping
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from searchdrift.cassette import ExecuteResult, execute_trial
from searchdrift.client import VendorClient
from searchdrift.enums import ErrorKind, GoldSetStatus, RunMode, RunStatus, TrialStatus
from searchdrift.ledger import (
    BudgetExceededError,
    VendorDisabledError,
    credits_used,
    mark_uncertain,
    reserve_credit,
    settle_credit,
    settlement_state,
)
from searchdrift.models import GoldSet, Question, Run, Score, Trial, Vendor
from searchdrift.ratelimit import Limiter
from searchdrift.score_store import score_run, score_trial
from searchdrift.trial_queue import (
    Claim,
    claim_trial,
    finish_trial,
    heartbeat,
    reclaim_expired,
    renew_lease,
)
from searchdrift.vendors import get_adapter
from searchdrift.vendors.types import VendorAdapter

log = logging.getLogger(__name__)

# How long an idle worker waits before it looks at the queue again.
POLL_SECONDS = 1.0

OPEN_TRIALS = (TrialStatus.PENDING, TrialStatus.RUNNING)
OPEN_RUNS = (RunStatus.PENDING, RunStatus.RUNNING)

# Exceptions a parser raises on a response shape it doesn't understand
# (a missing key, a null where a list was expected, invalid JSON).
PARSE_ERRORS = (KeyError, TypeError, ValueError, AttributeError)


class RunError(Exception):
    """A run can't be created or executed (bad config, wrong state)."""


class _RunAborted(Exception):
    """An expected run-level stop (budget used up, kill switch). Not a bug:
    work_once records it on the run and returns instead of re-raising."""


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


# The folder this package's code lives in. A test can point it elsewhere.
PACKAGE_DIR = Path(__file__).resolve().parent


def get_code_version() -> str:
    """Which SearchDrift code ran: a git SHA (+ "-dirty"), or the package version.

    Adapters and the scorer are code: a different version means a different
    instrument (Run.md §5). "-dirty" stops a run from claiming a SHA whose
    code it didn't actually run.

    In order:
      1. CODE_VERSION, set when a Docker image is built (no git inside).
      2. git, asked about SearchDrift's OWN folder, not the current one: run
         from a user's project, the current folder is THEIR repository.
         Only if this package's files are tracked by that repository, so a
         virtualenv inside a user's repository doesn't give their SHA either.
      3. The installed package version ("searchdrift==0.1.0"), e.g. installed
         from PyPI. Also when git is not installed. Never raises: a missing
         git must not stop a run.
    """
    if version := os.environ.get("CODE_VERSION"):
        return version
    try:
        git = lambda *args: subprocess.run(  # noqa: E731
            ["git", "-C", str(PACKAGE_DIR), *args], capture_output=True, text=True, check=True
        ).stdout.strip()
        git("ls-files", "--error-unmatch", "__init__.py")  # fails if not tracked here
        sha = git("rev-parse", "HEAD")
        dirty = git("status", "--porcelain", "--untracked-files=no")
        return f"{sha}-dirty" if dirty else sha
    except (OSError, subprocess.CalledProcessError):  # no git, not a repo, not tracked
        return f"searchdrift=={package_version('searchdrift')}"


# ---------------------------------------------------------------------------
# create_run
# ---------------------------------------------------------------------------


async def create_run(
    db: AsyncSession,
    gold_set_id: uuid.UUID,
    config: RunConfig,
    code_version: str | None = None,
    idempotency_key: str | None = None,
) -> Run:
    """Validate, then insert one pending Run and ALL its Trials (Run.md §8).

    One trial per question × vendor × repeat, repeat_index 1..repeats.
    The caller commits.

    Raises:
        RunError: gold set missing or not frozen, vendor unknown/disabled/
            without adapter, replay source run missing, live run on a vendor
            with no cost (never synced from vendors.yaml), live run that
            needs more credits than a vendor has left.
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
        calls = len(question_ids) * config.repeats
        for vendor_id in config.vendors:
            vendor = vendors[vendor_id]
            if vendor.usd_per_call is None:
                raise RunError(
                    f"Vendor {vendor_id!r} has no cost: add it to vendors.yaml "
                    f"and run `searchdrift vendors sync`"
                )
            needed = calls * vendor.credits_per_call
            left = vendor.budget_credits - await credits_used(db, vendor)
            if needed > left:
                raise RunError(
                    f"Vendor {vendor_id!r} needs {needed} credits ({calls} calls × "
                    f"{vendor.credits_per_call}) but has {left} left "
                    f"(budget {vendor.budget_credits}, {vendor.budget_period})"
                )

    run = Run(
        gold_set_id=gold_set_id,
        config=config.model_dump(mode="json"),  # mode="json": UUID → str for JSONB
        code_version=code_version or get_code_version(),
        idempotency_key=idempotency_key,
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
# Executing: execute_run / run_worker → work_once → _run_trial
# ---------------------------------------------------------------------------


async def execute_run(
    db: AsyncSession,
    run_id: uuid.UUID,
    clients: Mapping[str, VendorClient] | None = None,
    limiter: Limiter | None = None,
) -> Counter[TrialStatus]:
    """Work on one run until it is finished. Returns trial counts by status.

    A run that a crashed process left half done is resumed. Other workers may
    work on the same run meanwhile; this waits for their trials too.

    `clients` (live mode only): one open VendorClient per vendor of the run.
    The caller owns their lifetime (see client.open_vendor_clients).
    `limiter` (live mode only): see pipeline.open_limiter. Every live call
    waits for a token from its vendor's bucket first.

    Outcomes:
    - A failed TRIAL (timeout, replay miss, parse error) is recorded and the
      loop goes on: the run still completes (Run.md §7).
    - Budget used up / vendor disabled (checked before every live call): the
      run is marked failed, unfinished trials skipped, and this returns normally.
    - An unexpected exception (our bug): same marking, then re-raised.

    Raises:
        RunError: the run doesn't exist, is already finished, or a live run is
            missing a client for one of its vendors or the rate limiter.
    """
    run = await db.get(Run, run_id)
    if run is None:
        raise RunError(f"Run {run_id} not found")
    if run.status not in OPEN_RUNS:
        raise RunError(f"Run {run_id} is already finished (status: {run.status})")
    config = RunConfig.model_validate(run.config)
    if config.mode is RunMode.LIVE:
        # Checked before anything is claimed: nothing changes on failure.
        missing = [v for v in config.vendors if v not in (clients or {})]
        if missing:
            raise RunError(f"Live run needs a client for: {', '.join(missing)}")
        await check_limiter(limiter)
    await db.commit()  # end the read transaction

    worker_id = new_worker_id()
    while True:
        if await work_once(db, worker_id, clients, limiter, run_id):
            continue
        status = await db.scalar(select(Run.status).where(Run.id == run_id))
        await db.commit()
        if status not in OPEN_RUNS:
            return await trial_counts(db, run_id)
        # Nothing to claim, but the run is open: another worker holds the last
        # trials. Wait until they finish, or until their leases expire.
        await asyncio.sleep(POLL_SECONDS)


async def run_worker(
    db: AsyncSession,
    worker_id: str,
    clients: Mapping[str, VendorClient],
    limiter: Limiter,
    stop: asyncio.Event,
) -> None:
    """Take trials from any open run until `stop` is set.

    Graceful: stop is only looked at between trials. The current one is
    finished, saved and scored, so no lease is left behind to expire.

    A bug fails the run it happened in, not the worker: other runs go on.
    """
    while not stop.is_set():
        try:
            worked = await work_once(db, worker_id, clients, limiter)
        except Exception:
            log.exception("trial crashed; its run is marked failed")
            # If the database itself is gone, marking the run failed as well,
            # and this probe ends the worker: its lease expires and another
            # worker takes the trial over.
            await db.rollback()
            await db.execute(select(1))
            await db.commit()
            worked = False  # pause, so errors never become a hot loop
        if not worked:
            # Polling: simple, and 1 cheap query per second is nothing for
            # Postgres. LISTEN/NOTIFY would save up to 1 s of waiting per run.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_SECONDS)  # wakes at once on stop


def new_worker_id() -> str:
    """Who holds a lease. Host and pid are for people reading the table; the
    random part makes it unique (pids are reused, containers often get pid 1)."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def check_limiter(limiter: Limiter | None) -> None:
    """Raise RunError if live calls couldn't be rate limited."""
    if limiter is None:
        raise RunError("Live run needs a rate limiter")
    try:
        await limiter.ping()
    except Exception as exc:
        raise RunError(f"Rate limiter unreachable: {exc}") from exc


async def work_once(
    db: AsyncSession,
    worker_id: str,
    clients: Mapping[str, VendorClient] | None,
    limiter: Limiter | None,
    run_id: uuid.UUID | None = None,
) -> bool:
    """One step: reclaim dead workers' trials, then claim and do one trial.

    Returns False if there was nothing to claim. Commits itself.
    """
    await reclaim_expired(db, run_id)
    await db.commit()

    claim = await claim_trial(db, worker_id, run_id)
    if claim is None:
        await db.commit()
        # Usually a no-op. It matters when a worker died after the last trial
        # of a run but before closing the run.
        await _finish_runs(db, run_id)
        return False
    try:
        await _run_trial(db, claim, clients, limiter)
    except _RunAborted as exc:
        await db.rollback()  # undo the claim of the trial that couldn't reserve
        await _fail_run(db, claim.run_id, str(exc))
        await db.commit()
        return True
    except Exception as exc:
        await db.rollback()  # drop the uncommitted part of the current trial
        error = f"{type(exc).__name__}: {exc}"
        # Our trial may still be leased to us. Close it now instead of leaving
        # it to expire. (No-op if its result was already committed.)
        if await finish_trial(db, claim, TrialStatus.FAILED, ErrorKind.INTERNAL, error):
            await mark_uncertain(db, claim.trial_id, claim.attempt)
        await _fail_run(db, claim.run_id, error)
        await db.commit()
        raise
    await _finish_runs(db, claim.run_id)
    return True


async def _run_trial(
    db: AsyncSession,
    claim: Claim,
    clients: Mapping[str, VendorClient] | None,
    limiter: Limiter | None,
) -> None:
    """One claimed trial: (reserve →) call → record (+ settle) → score.

    Enters with T1 open (the claim, uncommitted) and commits itself.
    """
    config = RunConfig.model_validate(claim.run_config)
    live = config.mode is RunMode.LIVE
    client = None
    if live:
        missing = [v for v in config.vendors if v not in (clients or {})]
        if missing:
            # All the run's vendors, not just this trial's: stop before the
            # first credit is spent, not halfway through the run.
            raise _RunAborted(f"This worker has no API key for: {', '.join(missing)}")
        client = clients[claim.vendor_id]
        try:
            # Locks the vendor row and reads enabled + budget NOW, so a kill
            # switch or budget change made mid-run applies to this very call.
            await reserve_credit(db, claim.vendor_id, claim.trial_id, claim.attempt)
        except (BudgetExceededError, VendorDisabledError) as exc:
            raise _RunAborted(str(exc)) from exc
        # reserve_credit just re-read the vendor row, so this is fresh too.
        per_minute = (await db.get(Vendor, claim.vendor_id)).rate_limit_per_min
    # T1 ends: claim and reservation are on the books together, BEFORE the call
    # (a crash during the call leaves both behind, for reclaim_expired), and
    # the vendor lock is released so other workers can reserve meanwhile.
    await db.commit()

    adapter = get_adapter(claim.vendor_id)
    # db.bind is the engine: the heartbeat opens its own short sessions on it.
    async with heartbeat(async_sessionmaker(db.bind, expire_on_commit=False), claim):
        if live:
            # Shared across all workers; may sleep (Firecrawl: 1 call / 7.5 s).
            await limiter.acquire(claim.vendor_id, per_minute)
            # Last check before spending. A process can be frozen for minutes
            # (laptop asleep) and wake up here with its lease long gone.
            held = await renew_lease(db, claim)
            await db.commit()
            if not held:
                log.warning("trial %s was reclaimed before its call", claim.trial_id)
                return
        # Live: the HTTP call inside runs with no transaction open. The first
        # DB write after it (recording the cassette) begins T2.
        result = await execute_trial(
            db=db,
            adapter=adapter,
            question_text=claim.question_text,
            vendor_id=claim.vendor_id,
            repeat_index=claim.repeat_index,
            k=config.k,
            client=client,
            replay_from_run_id=config.replay_from_run_id,
        )
    status, error_kind, error = _outcome(adapter, result)

    written = await finish_trial(
        db,
        claim,
        status,
        error_kind,
        error,
        # Kept on failures too (e.g. a 500 body): the evidence of what happened.
        cassette_id=result.cassette.id if result.cassette else None,
    )
    if not written:
        # Fenced: we were too slow and the trial was given to someone else.
        # Dropping everything (cassette too) keeps exactly one result per
        # trial. The credit stays counted: reclaim marked it uncertain.
        await db.rollback()
        log.warning("late result for trial %s rejected", claim.trial_id)
        return
    if live:
        await settle_credit(db, claim.trial_id, settlement_state(result), claim.attempt)
    # T2 ends: the outcome, the (paid) response and the settled credit are
    # durable together, before scoring. A scorer bug can then never lose a
    # response we paid for; a missing score can be recomputed (score_run).
    await db.commit()

    if status is TrialStatus.SUCCEEDED:
        await score_trial(db, claim.trial_id)
        await db.commit()  # T3


async def _finish_runs(db: AsyncSession, run_id: uuid.UUID | None) -> None:
    """Close every open run with no open trials left (or just run_id). Commits.

    Every worker checks after every trial, so nobody has to know it was last.
    The UPDATE is guarded: if two workers get here together, one changes 0 rows.
    """
    open_trials = select(Trial.id).where(Trial.run_id == Run.id, Trial.status.in_(OPEN_TRIALS))
    query = select(Run.id).where(Run.status.in_(OPEN_RUNS), ~open_trials.exists())
    if run_id is not None:
        query = query.where(Run.id == run_id)
    for done_id in (await db.scalars(query)).all():
        try:
            unscored = await db.scalar(
                select(func.count())
                .select_from(Trial)
                .outerjoin(Score, Score.trial_id == Trial.id)
                .where(
                    Trial.run_id == done_id,
                    Trial.status == TrialStatus.SUCCEEDED,
                    Score.id.is_(None),
                )
            )
            if unscored:  # a worker died between T2 and T3
                await score_run(db, done_id)
        except Exception as exc:
            await db.rollback()
            await _fail_run(db, done_id, f"{type(exc).__name__}: {exc}")
            await db.commit()
            raise
        await db.execute(
            update(Run)
            .where(Run.id == done_id, Run.status.in_(OPEN_RUNS))
            .values(status=RunStatus.COMPLETED, finished_at=func.now())
        )
    await db.commit()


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
    """Run-level failure: run → failed; unfinished trials → skipped (Trial.md §5).

    Trials other workers are running right now are left to finish: their calls
    are already paid for. Trials before run: the lock order of trial_queue.py.
    """
    await db.execute(
        update(Trial)
        .where(Trial.run_id == run_id, Trial.status == TrialStatus.PENDING)
        .values(status=TrialStatus.SKIPPED)
    )
    await db.execute(
        update(Run)
        .where(Run.id == run_id, Run.status.in_(OPEN_RUNS))  # the first error wins
        .values(status=RunStatus.FAILED, error=error, finished_at=func.now())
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
    Zero network, zero credits. Commits (execution commits per trial).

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
