"""Read-only summaries of a run: per-vendor scores and replay comparison.

Week 2's deliverable needs two answers from the database:
  1. How did each vendor do on this run?        → vendor_summary(), failures()
  2. Does replaying the run give the same scores? → compare_scores()

Both are plain SQL aggregates over trials + scores. Nothing here writes.
Statistics (confidence intervals, drift tests) arrive in week 5; these are
point estimates only.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from searchdrift.enums import TrialStatus
from searchdrift.models import Cassette, Question, Score, Trial


@dataclass(frozen=True)
class VendorSummary:
    vendor_id: str
    scoring_unit: str | None  # None = all questions of this vendor (the ROLLUP row)
    trials: int
    succeeded: int
    failed: int
    skipped: int
    # Means over SCORED trials only (a failed trial has no score; Score.md).
    precision: float | None
    recall: float | None
    f1: float | None
    p50_latency_ms: float | None


async def vendor_summary(db: AsyncSession, run_id: uuid.UUID) -> list[VendorSummary]:
    """One row per (vendor, scoring unit), plus one total row per vendor.

    Split by scoring unit because the two kinds aren't comparable: a URL
    question has one gold URL, so its precision is capped at 1/k (Score.md §10).

    ONE query: GROUP BY vendor_id, ROLLUP(scoring_unit) returns the per-unit
    groups AND each vendor's total (scoring_unit NULL) in the same pass.
    """
    status_count = lambda s: func.count().filter(Trial.status == s)  # noqa: E731
    query = (
        select(
            Trial.vendor_id,
            Question.scoring_unit,
            func.count(),
            status_count(TrialStatus.SUCCEEDED),
            status_count(TrialStatus.FAILED),
            status_count(TrialStatus.SKIPPED),
            func.avg(Score.precision),
            func.avg(Score.recall),
            func.avg(Score.f1),
            # Median latency of calls that got a response (cassette exists).
            func.percentile_cont(0.5).within_group(Cassette.latency_ms),
        )
        .join(Question, Question.id == Trial.question_id)
        .outerjoin(Score, Score.trial_id == Trial.id)  # outer: failed trials still count
        .outerjoin(Cassette, Cassette.id == Trial.cassette_id)
        .where(Trial.run_id == run_id)
        .group_by(Trial.vendor_id, func.rollup(Question.scoring_unit))
        # NULLS LAST puts each vendor's total row after its per-unit rows.
        .order_by(Trial.vendor_id, Question.scoring_unit.asc().nulls_last())
    )
    return [VendorSummary(*row) for row in (await db.execute(query)).all()]


@dataclass(frozen=True)
class FailureGroup:
    vendor_id: str
    error_kind: str
    count: int
    example: str | None  # one error message, to see what went wrong


async def failures(db: AsyncSession, run_id: uuid.UUID) -> list[FailureGroup]:
    """Failed trials grouped by vendor and error kind, with one example message."""
    query = (
        select(Trial.vendor_id, Trial.error_kind, func.count(), func.min(Trial.error))
        .where(Trial.run_id == run_id, Trial.status == TrialStatus.FAILED)
        .group_by(Trial.vendor_id, Trial.error_kind)
        .order_by(Trial.vendor_id, Trial.error_kind)
    )
    return [FailureGroup(*row) for row in (await db.execute(query)).all()]


@dataclass(frozen=True)
class ScoreComparison:
    identical: int  # trials scored in both runs with the same P, R and F1
    different: list[tuple[str, str, int]]  # (question key, vendor, repeat) that differ
    only_in_a: int  # scored in run A, not in run B (e.g. replay miss)
    only_in_b: int


async def compare_scores(db: AsyncSession, run_a: uuid.UUID, run_b: uuid.UUID) -> ScoreComparison:
    """Pair the trials of two runs on (question, vendor, repeat) and compare scores.

    Used to prove replay is exact: same cassette + same frozen question + same
    scorer code must give the SAME numbers. So the comparison is exact float
    equality, not "close enough": any difference means something is not
    deterministic, which is a bug.
    """
    a, b = aliased(Trial), aliased(Trial)  # the same table, twice: run A's and run B's
    sa, sb = aliased(Score), aliased(Score)
    # LEFT JOINs from run A: a replay has exactly its source's trials (same
    # gold set, vendors and repeats), so every B trial has an A partner.
    rows = (
        await db.execute(
            select(Question.key, a.vendor_id, a.repeat_index, sa, sb)
            .select_from(a)
            .join(Question, Question.id == a.question_id)
            .join(
                b,
                and_(
                    b.run_id == run_b,
                    b.question_id == a.question_id,
                    b.vendor_id == a.vendor_id,
                    b.repeat_index == a.repeat_index,
                ),
                isouter=True,
            )
            .outerjoin(sa, sa.trial_id == a.id)
            .outerjoin(sb, sb.trial_id == b.id)
            .where(a.run_id == run_a)
            .order_by(Question.key, a.vendor_id, a.repeat_index)
        )
    ).all()

    identical, different, only_a, only_b = 0, [], 0, 0
    for key, vendor_id, repeat, score_a, score_b in rows:
        if score_a is None and score_b is None:
            continue  # unscored in both (failed/skipped both times): nothing to compare
        if score_b is None:
            only_a += 1
        elif score_a is None:
            only_b += 1
        elif (score_a.precision, score_a.recall, score_a.f1) == (
            score_b.precision,
            score_b.recall,
            score_b.f1,
        ):
            identical += 1
        else:
            different.append((key, vendor_id, repeat))
    return ScoreComparison(identical, different, only_a, only_b)


# ---------------------------------------------------------------------------
# Text output for scripts
# ---------------------------------------------------------------------------


def _num(x: float | None) -> str:
    return "-" if x is None else f"{x:.3f}"


async def report_text(db: AsyncSession, run_id: uuid.UUID) -> str:
    """The per-vendor table + failure lines of a run, as printable text."""
    lines = [
        f"Report for run {run_id}",
        f"{'vendor':<10} {'unit':<9} {'trials':>6} {'ok':>4} {'fail':>4} {'skip':>4} "
        f"{'P':>6} {'R':>6} {'F1':>6} {'p50 ms':>7}",
    ]
    for r in await vendor_summary(db, run_id):
        latency = "-" if r.p50_latency_ms is None else f"{r.p50_latency_ms:.0f}"
        lines.append(
            f"{r.vendor_id:<10} {r.scoring_unit or 'ALL':<9} {r.trials:>6} {r.succeeded:>4} "
            f"{r.failed:>4} {r.skipped:>4} {_num(r.precision):>6} {_num(r.recall):>6} "
            f"{_num(r.f1):>6} {latency:>7}"
        )
    for f in await failures(db, run_id):
        lines.append(f"  FAILED {f.vendor_id}: {f.count} × {f.error_kind} (e.g. {f.example})")
    lines.append("Means are over scored trials; URL questions cap precision at 1/k (Score.md §10).")
    return "\n".join(lines)


def comparison_text(result: ScoreComparison, a_name: str, b_name: str) -> str:
    """One line if identical; else counts + the first 20 differing trials."""
    lines = [f"{result.identical} scores identical"]
    if result.different or result.only_in_a or result.only_in_b:
        lines.append(
            f"MISMATCH: {len(result.different)} different, "
            f"{result.only_in_a} only in {a_name}, {result.only_in_b} only in {b_name}"
        )
        lines += [
            f"  {key} / {vendor} / repeat {rep}" for key, vendor, rep in result.different[:20]
        ]
    return "\n".join(lines)
    
