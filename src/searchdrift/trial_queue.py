"""The job queue: the trials table, plus four operations on it.

  claim_trial      take one pending trial, with a lease  (SKIP LOCKED)
  renew_lease /    "I'm still alive": push the lease's end forward
  heartbeat
  finish_trial     write the result, only if the lease is still ours  (fencing)
  reclaim_expired  take trials back from workers that stopped renewing

A lease is a claim with an end time. A worker that dies can't say so, but its
lease runs out, and any other worker can then take the trial back.

Times come from the database (now()), never from a worker's clock: workers on
different machines must agree on whether a lease has expired.

Lock order, everywhere: trial → run → vendor. Two transactions that take the
same locks in the same order can wait for each other, but can't deadlock.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from searchdrift.config import get_settings
from searchdrift.enums import ErrorKind, RunStatus, TrialStatus
from searchdrift.ledger import mark_uncertain
from searchdrift.models import Question, Run, Trial

log = logging.getLogger(__name__)

# How long a silent worker keeps its trial. Short = fast recovery after a
# crash; too short = a slow but healthy worker loses its trial and the call is
# paid twice. 60 s with a renewal every 20 s tolerates two missed heartbeats.
LEASE = timedelta(seconds=get_settings().lease_seconds)
HEARTBEAT_SECONDS = LEASE.total_seconds() / 3

# A trial that kills every worker that touches it must stop being retried.
# Counts claims, so it only goes above 1 after a crash: a vendor timeout is a
# RESULT (it's what we measure) and is never retried.
MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class Claim:
    """One claimed trial: the work, and the proof that it's ours.

    (worker_id, attempt) is the fencing token. attempt goes up at every
    claim, so an old claim on the same trial never matches a newer one.
    """

    trial_id: uuid.UUID
    run_id: uuid.UUID
    vendor_id: str
    repeat_index: int
    question_text: str
    run_config: dict
    worker_id: str
    attempt: int

    def still_held(self) -> tuple:
        """WHERE conditions: this exact claim still owns the trial."""
        return (
            Trial.id == self.trial_id,
            Trial.status == TrialStatus.RUNNING,
            Trial.lease_owner == self.worker_id,
            Trial.attempts == self.attempt,
        )


async def claim_trial(
    db: AsyncSession, worker_id: str, run_id: uuid.UUID | None = None
) -> Claim | None:
    """Claim one pending trial (oldest run first), or None. The caller commits.

    run_id limits the search to one run (`run execute`); None = any open run.

    FOR UPDATE SKIP LOCKED: lock the row we pick, and step over rows another
    worker is claiming at this moment. Without SKIP LOCKED, every worker would
    queue up behind the same first row.
    """
    query = (
        select(
            Trial.id,
            Trial.run_id,
            Trial.vendor_id,
            Trial.repeat_index,
            Trial.attempts,
            Question.text,
            Run.config,
        )
        .join(Run, Run.id == Trial.run_id)
        .join(Question, Question.id == Trial.question_id)
        .where(
            Trial.status == TrialStatus.PENDING,
            Run.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
        .order_by(Run.created_at, Question.key, Trial.vendor_id, Trial.repeat_index)
        .limit(1)
        .with_for_update(of=Trial, skip_locked=True)
    )
    if run_id is not None:
        query = query.where(Trial.run_id == run_id)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        return None

    claim = Claim(
        trial_id=row.id,
        run_id=row.run_id,
        vendor_id=row.vendor_id,
        repeat_index=row.repeat_index,
        question_text=row.text,
        run_config=row.config,
        worker_id=worker_id,
        attempt=row.attempts + 1,
    )
    await db.execute(
        update(Trial)
        .where(Trial.id == claim.trial_id)
        .values(
            status=TrialStatus.RUNNING,
            attempts=claim.attempt,
            lease_owner=worker_id,
            lease_expires_at=func.now() + LEASE,
            started_at=func.now(),
        )
    )
    # The first claim of a run starts it. Guarded: changes 0 rows after that.
    await db.execute(
        update(Run)
        .where(Run.id == claim.run_id, Run.status == RunStatus.PENDING)
        .values(status=RunStatus.RUNNING, started_at=func.now())
    )
    return claim


async def renew_lease(db: AsyncSession, claim: Claim) -> bool:
    """Extend the lease. False: we lost it, the trial is someone else's now."""
    result = await db.execute(
        update(Trial)
        .where(*claim.still_held())
        .values(lease_expires_at=func.now() + LEASE)
    )
    return result.rowcount == 1


@asynccontextmanager
async def heartbeat(
    sessions: async_sessionmaker, claim: Claim, every: float | None = None
) -> AsyncIterator[None]:
    """Renew the lease in the background while the body runs.

    Needs its own sessions: the worker's session is busy, and one session
    can't run two queries at once.
    """
    every = HEARTBEAT_SECONDS if every is None else every
    stop = asyncio.Event()

    async def beat() -> None:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=every)
                return  # the work is done
            except TimeoutError:
                pass  # time for the next beat
            try:
                async with sessions() as db:
                    held = await renew_lease(db, claim)
                    await db.commit()
            except Exception as exc:  # a database blip: the next beat may work
                log.warning("heartbeat failed for trial %s: %s", claim.trial_id, exc)
                continue
            if not held:
                # Don't interrupt the work: finish_trial will reject its result.
                log.warning("lost the lease on trial %s", claim.trial_id)
                return

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        # Ask it to stop; don't task.cancel(). Cancelling in the middle of a
        # query breaks the database connection that query runs on.
        stop.set()
        await task


async def finish_trial(
    db: AsyncSession,
    claim: Claim,
    status: TrialStatus,
    error_kind: ErrorKind | None = None,
    error: str | None = None,
    cassette_id: uuid.UUID | None = None,
) -> bool:
    """Write the final result and drop the lease. The caller commits.

    False = fenced: the trial was reclaimed while we worked. Nothing was
    written, and the caller must roll back whatever else it did.

    A lease that expired but that nobody reclaimed yet still passes: the
    result is good, and refusing it would waste a paid call.
    """
    result = await db.execute(
        update(Trial)
        .where(*claim.still_held())
        .values(
            status=status,
            error_kind=error_kind,
            error=error,
            cassette_id=cassette_id,
            lease_owner=None,
            lease_expires_at=None,
            finished_at=func.now(),
        )
    )
    return result.rowcount == 1


async def reclaim_expired(db: AsyncSession, run_id: uuid.UUID | None = None) -> int:
    """Take trials back from dead workers. Returns how many. The caller commits.

    Each one goes back to pending, or to failed after MAX_ATTEMPTS (or if its
    run already ended). The dead worker's reservation becomes `uncertain`: it
    may have made the call, so it stays counted. The next attempt reserves its
    own credit.

    Every worker runs this; no separate "reaper" process that could itself die.
    """
    query = (
        select(Trial.id, Trial.attempts, Trial.lease_owner, Run.status.label("run_status"))
        .join(Run, Run.id == Trial.run_id)
        .where(Trial.status == TrialStatus.RUNNING, Trial.lease_expires_at < func.now())
        .with_for_update(of=Trial, skip_locked=True)
    )
    if run_id is not None:
        query = query.where(Trial.run_id == run_id)
    expired = (await db.execute(query)).all()

    for row in expired:
        retry = row.attempts < MAX_ATTEMPTS and row.run_status == RunStatus.RUNNING
        if retry:
            values = {"status": TrialStatus.PENDING}
        else:
            values = {
                "status": TrialStatus.FAILED,
                "error_kind": ErrorKind.INTERNAL,
                "error": f"worker lost on attempt {row.attempts} (last: {row.lease_owner})",
                "finished_at": func.now(),
            }
        await db.execute(
            update(Trial)
            .where(Trial.id == row.id)
            .values(lease_owner=None, lease_expires_at=None, **values)
        )
        await mark_uncertain(db, row.id, row.attempts)
        log.warning(
            "reclaimed trial %s from %s after attempt %d: %s",
            row.id, row.lease_owner, row.attempts, "retry" if retry else "failed",
        )

    # A run can fail at the very moment one of its trials goes back to pending
    # above. Nobody claims from a failed run, so close such a trial here.
    await db.execute(
        update(Trial)
        .where(
            Trial.status == TrialStatus.PENDING,
            Trial.run_id == Run.id,
            Run.status == RunStatus.FAILED,
            *([Trial.run_id == run_id] if run_id is not None else []),
        )
        .values(status=TrialStatus.SKIPPED)
        .execution_options(synchronize_session=False)
    )
    return len(expired)
