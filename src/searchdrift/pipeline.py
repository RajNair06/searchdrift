"""The benchmark pipeline: every operation the CLI and the API offer, in one place.

The CLI (cli.py) and the API (api/app.py) are thin front doors: they turn
arguments or JSON into calls to these functions and print or return the
results. Neither holds logic of its own, so both behave the same way and the
tests target this module once.

Transactions: functions here never commit, except where they say so
(execution commits per trial, like the runner). The caller (a CLI command,
an API request) decides when its unit of work is done.
"""

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from searchdrift.client import open_vendor_clients
from searchdrift.config import Settings
from searchdrift.enums import GoldSetStatus, RunMode, RunStatus, TrialStatus
from searchdrift.gold import load_gold_file
from searchdrift.gold_store import freeze_gold_set, sync_gold_set
from searchdrift.ledger import credits_used
from searchdrift.models import GoldSet, Question, Run, Score, Trial, Vendor
from searchdrift.ratelimit import Limiter, LocalRateLimiter, RateLimiter, bucket_shape
from searchdrift.report import ScoreComparison, compare_scores
from searchdrift.runner import (
    RunConfig,
    RunError,
    check_limiter,
    create_run,
    execute_run,
    replay_run,
    run_worker,
)
from searchdrift.runner import trial_counts as _trial_counts
from searchdrift.vendor_config import SyncResult, load_vendor_file, sync_vendors


class NotFoundError(RunError):
    """A gold set, run or vendor that doesn't exist (API: 404)."""


class ConflictError(RunError):
    """The request clashes with what exists: an idempotency key reused for a
    different run, or an estimate above the caller's max_usd (API: 409)."""


# ---------------------------------------------------------------------------
# Gold sets and vendors
# ---------------------------------------------------------------------------


async def load_gold_set(db: AsyncSession, path: str | Path, freeze: bool) -> GoldSet:
    """Sync a gold-set YAML file into its draft GoldSet, and optionally freeze it.

    The file is validated before any DB write. Sync and freeze happen in the
    caller's one transaction: both land or neither does.
    """
    gold_file = load_gold_file(path)
    gold_set = await sync_gold_set(db, gold_file)
    if freeze:
        gold_set = await freeze_gold_set(db, gold_file.version)
    return gold_set


@dataclass(frozen=True)
class GoldSetInfo:
    version: int
    status: str
    questions: int
    description: str


async def list_gold_sets(db: AsyncSession) -> list[GoldSetInfo]:
    rows = await db.execute(
        select(GoldSet.version, GoldSet.status, func.count(Question.id), GoldSet.description)
        .outerjoin(Question, Question.gold_set_id == GoldSet.id)
        .group_by(GoldSet.id)
        .order_by(GoldSet.version)
    )
    return [GoldSetInfo(*row) for row in rows.all()]


async def resolve_gold_set(db: AsyncSession, version: int | None) -> GoldSet:
    """The frozen gold set to run. None = the newest frozen one."""
    query = select(GoldSet).where(GoldSet.status == GoldSetStatus.FROZEN)
    if version is not None:
        query = query.where(GoldSet.version == version)
    gold_set = await db.scalar(query.order_by(GoldSet.version.desc()).limit(1))
    if gold_set is None:
        which = f"v{version}" if version is not None else "any version"
        raise NotFoundError(f"No frozen gold set ({which}): `searchdrift goldset load --freeze`")
    return gold_set


async def sync_vendor_file(db: AsyncSession, path: str | Path) -> SyncResult:
    """vendors.yaml → vendor rows. Validated before any DB write. Caller commits."""
    return await sync_vendors(db, load_vendor_file(path))


@dataclass(frozen=True)
class VendorStatus:
    id: str
    enabled: bool
    credits_per_call: int
    usd_per_call: Decimal | None
    budget_credits: int
    budget_period: str
    credits_used: int
    rate_limit_per_min: int

    @property
    def credits_left(self) -> int:
        return self.budget_credits - self.credits_used


async def list_vendors(db: AsyncSession) -> list[VendorStatus]:
    vendors = await db.scalars(select(Vendor).order_by(Vendor.id))
    return [
        VendorStatus(
            id=v.id,
            enabled=v.enabled,
            credits_per_call=v.credits_per_call,
            usd_per_call=v.usd_per_call,
            budget_credits=v.budget_credits,
            budget_period=v.budget_period,
            # One query per vendor: fine for a handful of vendors.
            credits_used=await credits_used(db, v),
            rate_limit_per_min=v.rate_limit_per_min,
        )
        for v in vendors
    ]


async def set_vendor_enabled(db: AsyncSession, vendor_id: str, enabled: bool) -> None:
    """The kill switch. Takes effect on the very next live call, even mid-run
    (reserve_credit re-reads it). Lasts until the next `vendors sync`."""
    vendor = await db.get(Vendor, vendor_id)
    if vendor is None:
        raise NotFoundError(f"Vendor {vendor_id!r} not found")
    vendor.enabled = enabled
    await db.flush()


# ---------------------------------------------------------------------------
# Planning a run: request → config → estimate
# ---------------------------------------------------------------------------


class RunRequest(BaseModel):
    """What a caller asks for. Shared by the CLI options and the API body."""

    model_config = ConfigDict(extra="forbid")

    goldset: int | None = None  # gold set version; None = newest frozen
    vendors: list[str] | None = None  # None = every enabled vendor
    k: int = Field(default=5, ge=1, le=10)
    repeats: int = Field(default=1, ge=1)


async def plan_live_run(db: AsyncSession, request: RunRequest) -> tuple[GoldSet, RunConfig]:
    """Fill in the defaults: which gold set, which vendors."""
    gold_set = await resolve_gold_set(db, request.goldset)
    vendors = request.vendors or list(
        await db.scalars(select(Vendor.id).where(Vendor.enabled).order_by(Vendor.id))
    )
    if not vendors:
        raise RunError("No enabled vendors: `searchdrift vendors sync`")
    try:
        config = RunConfig(mode=RunMode.LIVE, vendors=vendors, k=request.k, repeats=request.repeats)
    except ValueError as exc:  # pydantic's ValidationError is a ValueError
        raise RunError(str(exc)) from exc
    return gold_set, config


@dataclass(frozen=True)
class VendorEstimate:
    vendor_id: str
    calls: int
    credits: int
    credits_left: int
    usd: Decimal | None  # None: vendor has no usd_per_call (never synced)
    min_minutes: float  # from its rate limit alone; network time comes on top


@dataclass(frozen=True)
class RunEstimate:
    gold_set_version: int
    questions: int
    repeats: int
    vendors: list[VendorEstimate]

    @property
    def total_usd(self) -> Decimal | None:
        """Summed in USD on purpose: credits of different vendors are
        different units (a Tavily credit ≠ a Firecrawl credit) and can't be added."""
        if any(v.usd is None for v in self.vendors):
            return None
        return sum((v.usd for v in self.vendors), Decimal(0))

    @property
    def min_minutes(self) -> float:
        # Trials run one after another, so the slowest vendor paces the run.
        return max((v.min_minutes for v in self.vendors), default=0.0)

    @property
    def over_budget(self) -> list[str]:
        return [v.vendor_id for v in self.vendors if v.credits > v.credits_left]


async def estimate_run(db: AsyncSession, gold_set: GoldSet, config: RunConfig) -> RunEstimate:
    """What a live run would spend, per vendor. Reads only; spends nothing."""
    questions = await db.scalar(
        select(func.count()).select_from(Question).where(Question.gold_set_id == gold_set.id)
    )
    calls = questions * config.repeats
    estimates = []
    for vendor_id in config.vendors:
        vendor = await db.get(Vendor, vendor_id)
        if vendor is None:
            raise NotFoundError(f"Vendor {vendor_id!r} not found")
        capacity, _ = bucket_shape(vendor.rate_limit_per_min)
        estimates.append(
            VendorEstimate(
                vendor_id=vendor_id,
                calls=calls,
                credits=calls * vendor.credits_per_call,
                credits_left=vendor.budget_credits - await credits_used(db, vendor),
                usd=None if vendor.usd_per_call is None else calls * vendor.usd_per_call,
                # The bucket starts full: the first `capacity` calls don't wait.
                min_minutes=max(0, calls - capacity) / vendor.rate_limit_per_min,
            )
        )
    return RunEstimate(gold_set.version, questions, config.repeats, estimates)


# ---------------------------------------------------------------------------
# Creating a live run (idempotent)
# ---------------------------------------------------------------------------


async def create_live_run(
    db: AsyncSession,
    request: RunRequest,
    max_usd: Decimal | None = None,
    idempotency_key: str | None = None,
) -> tuple[Run, bool]:
    """Create a pending live run + its trials. Returns (run, created).

    Executes nothing: a worker does that (`searchdrift worker`, or
    `searchdrift run execute` for one run). The caller commits.

    max_usd: refuse if the estimate is above it. The API's stand-in for the
    CLI's "type yes": HTTP can't ask a question, so the caller states its
    limit up front and the server checks it.

    idempotency_key: the same key + the same request returns the SAME run
    (created=False) instead of a second one, so a client that retries after
    a timeout can't start two paid runs. The same key with a different
    request is a ConflictError.
    """
    gold_set, config = await plan_live_run(db, request)

    if idempotency_key is not None:
        existing = await _run_by_key(db, idempotency_key)
        if existing is not None:  # fast path: a retry of a request we already did
            return _same_request_or_conflict(existing, gold_set, config), False

    estimate = await estimate_run(db, gold_set, config)
    if max_usd is not None:
        total = estimate.total_usd
        if total is None or total > max_usd:
            raise ConflictError(f"Estimated cost ${total} is above max_usd ${max_usd}")

    try:
        # SAVEPOINT: if the INSERT hits the unique key, only this part rolls
        # back and the session stays usable for the re-read below.
        async with db.begin_nested():
            run = await create_run(db, gold_set.id, config, idempotency_key=idempotency_key)
    except IntegrityError:
        # Two requests with the same key passed the fast path at the same time;
        # the UNIQUE constraint let exactly one insert win. Return the winner's run.
        if idempotency_key is None:
            raise
        existing = await _run_by_key(db, idempotency_key)
        return _same_request_or_conflict(existing, gold_set, config), False
    return run, True


async def _run_by_key(db: AsyncSession, key: str) -> Run | None:
    return await db.scalar(select(Run).where(Run.idempotency_key == key))


def _same_request_or_conflict(run: Run, gold_set: GoldSet, config: RunConfig) -> Run:
    if run.gold_set_id != gold_set.id or run.config != config.model_dump(mode="json"):
        raise ConflictError(
            f"Idempotency key already used for run {run.id} with a different request"
        )
    return run


# ---------------------------------------------------------------------------
# Executing, replaying, inspecting
# ---------------------------------------------------------------------------


async def execute(db: AsyncSession, run_id: uuid.UUID, settings: Settings) -> Counter:
    """Work on one run until it is finished (or resume it). Commits per trial.

    Live: opens one HTTP client per vendor and the rate limiter
    for the run's lifetime. Replay: no network at all.
    """
    run = await db.get(Run, run_id)
    if run is None:
        raise NotFoundError(f"Run {run_id} not found")
    config = RunConfig.model_validate(run.config)
    if config.mode is RunMode.REPLAY:
        return await execute_run(db, run_id)

    async with (
        open_limiter(settings, db.bind) as limiter,
        open_vendor_clients(config.vendors, settings) as clients,
    ):
        return await execute_run(db, run_id, clients=clients, limiter=limiter)


# Any constant number. Advisory locks have no table: both sides just agree on it.
LIVE_CALLS_LOCK = 7_325_001


@asynccontextmanager
async def open_limiter(settings: Settings, engine: AsyncEngine) -> AsyncIterator[Limiter]:
    """The rate limiter for this process: Redis if REDIS_URL is set, else in memory.

    In memory is only safe while nobody else makes live calls. A Postgres
    advisory lock guarantees it: a lock on a number, held by a connection.
    - with Redis:     SHARED     any number of processes at once
    - without Redis:  EXCLUSIVE  one process, and no Redis ones beside it
    If the process dies, even by SIGKILL, its connection closes and Postgres
    frees the lock. A lock row or a pid file would stay behind.
    """
    mode = "_shared" if settings.redis_url else ""
    async with engine.connect() as conn:
        # AUTOCOMMIT: held for hours, so it mustn't sit in an open transaction.
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        if not await conn.scalar(text(f"SELECT pg_try_advisory_lock{mode}({LIVE_CALLS_LOCK})")):
            if settings.redis_url:
                raise RunError("A worker without Redis is running: stop it or give it REDIS_URL")
            raise RunError(
                "Another worker is running. Several workers need Redis to share "
                "their rate limits: set REDIS_URL for all of them"
            )
        try:
            if not settings.redis_url:
                yield LocalRateLimiter()
                return
            redis = Redis.from_url(settings.redis_url)
            try:
                limiter = RateLimiter(redis)
                await check_limiter(limiter)  # fail now, not on the first paid trial
                yield limiter
            finally:
                await redis.aclose()
        finally:
            # The connection goes back to the pool and stays open, so the lock
            # must be freed by hand.
            await conn.execute(text(f"SELECT pg_advisory_unlock{mode}({LIVE_CALLS_LOCK})"))


async def work(
    sessions: async_sessionmaker,
    settings: Settings,
    worker_id: str,
    vendor_ids: list[str],
    stop: asyncio.Event,
) -> None:
    """The worker process: take trials from any open run until `stop` is set.

    The HTTP clients stay open for the worker's whole life, so every run
    reuses the same warm connections.
    """
    async with (
        sessions() as db,
        open_limiter(settings, db.bind) as limiter,
        open_vendor_clients(vendor_ids, settings) as clients,
    ):
        await run_worker(db, worker_id, clients, limiter, stop)


async def replay_and_compare(db: AsyncSession, run_id: uuid.UUID) -> tuple[Run, ScoreComparison]:
    """Replay a run from its cassettes (free) and compare every score with it.

    Identical = the recordings + current code reproduce the run exactly.
    Commits (replay execution commits per trial).
    """
    if await db.get(Run, run_id) is None:
        raise NotFoundError(f"Run {run_id} not found")
    replay = await replay_run(db, run_id)
    return replay, await compare_scores(db, run_id, replay.id)


@dataclass(frozen=True)
class RunListItem:
    id: uuid.UUID
    created_at: datetime
    mode: RunMode
    status: RunStatus
    gold_set_version: int
    vendors: list[str]
    repeats: int
    trials: int
    succeeded: int
    replay_from_run_id: uuid.UUID | None  # the run a replay re-graded
    needs_replay: bool  # has grades from before the ranking metrics existed


async def list_runs(
    db: AsyncSession,
    limit: int = 20,
    mode: RunMode | None = None,
    status: RunStatus | None = None,
) -> list[RunListItem]:
    """Past runs, newest first."""
    page = select(Run)
    if mode is not None:
        page = page.where(Run.config["mode"].astext == mode.value)
    if status is not None:
        page = page.where(Run.status == status)
    # Cut to `limit` runs BEFORE joining trials, so the counts read only those
    # runs' trials and not the whole history.
    page = page.order_by(Run.created_at.desc(), Run.id).limit(limit).subquery()
    rows = await db.execute(
        select(
            page.c.id,
            page.c.created_at,
            page.c.status,
            page.c.config,
            GoldSet.version,
            func.count(Trial.id),
            func.count(Trial.id).filter(Trial.status == TrialStatus.SUCCEEDED),
            func.count(Score.id).filter(Score.reciprocal_rank.is_(None)),
        )
        .join(GoldSet, GoldSet.id == page.c.gold_set_id)
        .outerjoin(Trial, Trial.run_id == page.c.id)
        .outerjoin(Score, Score.trial_id == Trial.id)
        .group_by(page.c.id, page.c.created_at, page.c.status, page.c.config, GoldSet.version)
        .order_by(page.c.created_at.desc(), page.c.id)
    )
    items = []
    for run_id, created_at, run_status, raw_config, version, trials, succeeded, old in rows:
        config = RunConfig.model_validate(raw_config)
        items.append(
            RunListItem(
                id=run_id,
                created_at=created_at,
                mode=config.mode,
                status=run_status,
                gold_set_version=version,
                vendors=config.vendors,
                repeats=config.repeats,
                trials=trials,
                succeeded=succeeded,
                replay_from_run_id=config.replay_from_run_id,
                needs_replay=old > 0,
            )
        )
    return items


@dataclass(frozen=True)
class RunInfo:
    id: uuid.UUID
    status: RunStatus
    gold_set_version: int
    config: dict
    code_version: str
    error: str | None
    trials: dict[str, int]  # count per trial status


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> RunInfo:
    run = await db.get(Run, run_id)
    if run is None:
        raise NotFoundError(f"Run {run_id} not found")
    gold_set = await db.get(GoldSet, run.gold_set_id)
    counts = await _trial_counts(db, run_id)
    return RunInfo(
        id=run.id,
        status=run.status,
        gold_set_version=gold_set.version,
        config=run.config,
        code_version=run.code_version,
        error=run.error,
        trials={str(status): counts.get(status, 0) for status in TrialStatus},
    )
