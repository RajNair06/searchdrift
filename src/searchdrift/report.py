"""Read-only summaries of a run: per-vendor scores, comparison, ranking stability.

Four questions, answered from the database:
  1. How did each vendor do on this run?        → vendor_summary(), failures()
  2. Does replaying the run give the same scores? → compare_scores()
  3. Does the vendor return the same pages?     → ranking_stability(), repeat_stability()
  4. What is in the responses?                  → content_summary()
  5. Which kind of search is a vendor good at?  → intent_summary()
  6. Does other wording change the result?      → phrasing_summary()

Rephrasings (Question.variant_of) are left out of 1, 4 and 5: a question
asked in three wordings would count three times. Only 6 uses them. compare_scores() and the
stability functions pair single trials, so they keep them.

1 and 2 are SQL over trials + scores. 3 and 4 read the recorded responses, because
the returned URLs and texts are not stored in a column. Nothing here writes.
Quality metrics get a 95% bootstrap confidence interval over questions
(stats.py); drift tests come in v0.2.
"""

import json
import uuid
from collections import defaultdict
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import combinations
from statistics import fmean

from sqlalchemy import Double, Integer, and_, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from searchdrift.enums import ScoringUnit, TrialStatus
from searchdrift.models import Cassette, Question, Score, Trial, Vendor
from searchdrift.runner import RunError
from searchdrift.scoring import (
    answer_in_text,
    answering_results,
    constraint_coverage,
    constraints_in_one_result,
)
from searchdrift.stability import distinct_sites, rbo, url_overlap
from searchdrift.stats import (
    CONFIDENCE,
    RESAMPLES,
    bootstrap_ci,
    bootstrap_cis,
    paired_bootstrap_ci,
    paired_resamples,
)
from searchdrift.vendors import get_adapter
from searchdrift.vendors.types import SearchResult

# The graded columns of a Score, compared by compare_scores().
SCORE_METRICS = ("precision", "recall", "f1")
RANK_METRICS = ("reciprocal_rank", "ndcg_at_5", "context_chars", "chars_to_answer")

# Rough size of one LLM token in English text. Every LLM splits text its own
# way, so we store characters (exact) and show tokens as an estimate only.
CHARS_PER_TOKEN = 4

# The quality metrics that get a confidence interval, and how each is read
# from one Score row (None = not measured, e.g. graded before 2026-12-21).
# Same definitions as vendor_summary()'s SQL, so the interval surrounds the
# number in the table.
CI_METRICS = {
    "precision": lambda s: s.precision,
    "recall": lambda s: s.recall,
    "f1": lambda s: s.f1,
    **{
        f"hit_at_{k}": (
            lambda s, k=k: None if s.reciprocal_rank is None else float(s.reciprocal_rank >= 1 / k)
        )
        for k in (1, 3, 5)
    },
    "mrr": lambda s: s.reciprocal_rank,
    "ndcg_at_5": lambda s: s.ndcg_at_5,
}
# The metric names as a fixed set of choices, for the CLI and the API.
Metric = StrEnum("Metric", [(m, m) for m in CI_METRICS])

CI_LABELS = ("P", "R", "F1", "hit@1", "hit@3", "hit@5", "MRR", "nDCG@5")  # column titles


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
    p95_latency_ms: float | None
    # None for runs graded before 2026-12-21: replay the run to get them.
    hit_at_1: float | None  # share of scored trials with a relevant result at rank 1
    hit_at_3: float | None
    hit_at_5: float | None
    mrr: float | None  # mean reciprocal rank
    ndcg_at_5: float | None
    context_chars: float | None  # mean per response
    # Mean over trials that found an answer. Read it next to hit@5: a vendor
    # that only answers the easy questions looks good here.
    chars_to_answer: float | None
    success_rate: float | None  # succeeded / (succeeded + failed)
    # List price of all finished calls / hits. A hit is a call with at least one
    # relevant result among its k, not a correct final answer. Failed
    # calls count as paid. Uses today's price, also for old and replayed runs.
    usd_per_hit: float | None
    # {metric: (low, high)} for CI_METRICS, 95% bootstrap over questions;
    # None for a metric that was not measured.
    ci95: dict[str, tuple[float, float] | None] = field(default_factory=dict)


def _originals(run_id: uuid.UUID, intent: str | None) -> list:
    """WHERE conditions every average shares: no rephrasings, maybe one intent."""
    conditions = [Trial.run_id == run_id, Question.variant_of.is_(None)]
    if intent is not None:
        conditions.append(Question.intent == intent)
    return conditions


async def run_intents(db: AsyncSession, run_id: uuid.UUID) -> list[str]:
    """The intents of a run's questions, sorted. Empty for a gold set without them."""
    rows = await db.scalars(
        select(Question.intent)
        .join(Trial, Trial.question_id == Question.id)
        .where(*_originals(run_id, None), Question.intent.is_not(None))
        .distinct()
        .order_by(Question.intent)
    )
    return list(rows)


async def check_intent(db: AsyncSession, run_id: uuid.UUID, intent: str | None) -> list[str]:
    """Return the run's intents; raise if the asked one isn't among them.

    Without this a typo gives an empty table, which reads like "no data".
    """
    intents = await run_intents(db, run_id)
    if intent is not None and intent not in intents:
        raise RunError(
            f"No questions with intent {intent!r} in this run. "
            f"It has: {', '.join(intents) or 'no intents'}"
        )
    return intents


async def vendor_summary(
    db: AsyncSession, run_id: uuid.UUID, intent: str | None = None
) -> list[VendorSummary]:
    """One row per (vendor, scoring unit), plus one total row per vendor.

    Split by scoring unit because the two kinds aren't comparable: a URL
    question has one gold URL, so its precision is capped at 1/k (Score.md §10).

    ONE query: GROUP BY vendor_id, ROLLUP(scoring_unit) returns the per-unit
    groups AND each vendor's total (scoring_unit NULL) in the same pass.
    """
    status_count = lambda s: func.count().filter(Trial.status == s)  # noqa: E731
    succeeded = status_count(TrialStatus.SUCCEEDED)
    finished = succeeded + status_count(TrialStatus.FAILED)
    hits = func.count().filter(Score.recall > 0)
    # hit@k from the reciprocal rank: rank <= k ⟺ 1/rank >= 1/k. An old row's
    # NULL stays NULL here, and avg() skips it.
    hit_at = lambda k: cast(  # noqa: E731
        func.avg(cast(Score.reciprocal_rank >= 1 / k, Integer)), Double
    )
    query = (
        select(
            Trial.vendor_id,
            Question.scoring_unit,
            func.count(),
            succeeded,
            status_count(TrialStatus.FAILED),
            status_count(TrialStatus.SKIPPED),
            func.avg(Score.precision),
            func.avg(Score.recall),
            func.avg(Score.f1),
            # Median latency of calls that got a response (cassette exists).
            func.percentile_cont(0.5).within_group(Cassette.latency_ms),
            func.percentile_cont(0.95).within_group(Cassette.latency_ms),
            hit_at(1),
            hit_at(3),
            hit_at(5),
            func.avg(Score.reciprocal_rank),
            func.avg(Score.ndcg_at_5),
            cast(func.avg(Score.context_chars), Double),
            cast(func.avg(Score.chars_to_answer), Double),
            # nullif: 0 finished or 0 hits gives NULL ("-"), not a crash.
            cast(succeeded, Double) / func.nullif(finished, 0),
            # max(): one vendor per group, so one price.
            cast(func.max(Vendor.usd_per_call) * finished / func.nullif(hits, 0), Double),
        )
        .join(Vendor, Vendor.id == Trial.vendor_id)
        .join(Question, Question.id == Trial.question_id)
        .outerjoin(Score, Score.trial_id == Trial.id)  # outer: failed trials still count
        .outerjoin(Cassette, Cassette.id == Trial.cassette_id)
        .where(*_originals(run_id, intent))
        .group_by(Trial.vendor_id, func.rollup(Question.scoring_unit))
        # NULLS LAST puts each vendor's total row after its per-unit rows.
        .order_by(Trial.vendor_id, Question.scoring_unit.asc().nulls_last())
    )
    cis = await vendor_cis(db, run_id, intent)
    return [
        replace(r, ci95=cis.get((r.vendor_id, r.scoring_unit), {}))
        for r in (VendorSummary(*row) for row in (await db.execute(query)).all())
    ]


# values[(vendor, unit or None = all)][metric][question key] = [one value per scored repeat]
MetricValues = dict[tuple[str, str | None], dict[str, dict[str, list[float]]]]


async def _metric_values(
    db: AsyncSession, run_id: uuid.UUID, intent: str | None = None
) -> MetricValues:
    """Every scored trial's CI_METRICS values, grouped by question.

    The bootstrap needs the values, not just their mean, and resamples whole
    questions. Questions are in key order in every group: the bootstrap draws
    question POSITIONS, so without a fixed order the same seed could pick other
    questions and print another interval.
    """
    rows = await db.execute(
        select(Trial.vendor_id, Question.scoring_unit, Question.key, Score)
        .join(Score, Score.trial_id == Trial.id)  # inner: only scored trials, like avg()
        .join(Question, Question.id == Trial.question_id)
        .where(*_originals(run_id, intent))
        .order_by(Question.key, Trial.repeat_index)
    )
    values = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for vendor_id, unit, key, score in rows:
        for metric, read in CI_METRICS.items():
            value = read(score)
            if value is None:
                continue
            for group in ((vendor_id, unit), (vendor_id, None)):  # its unit + the ALL row
                values[group][metric][key].append(value)
    return values


async def vendor_cis(
    db: AsyncSession, run_id: uuid.UUID, intent: str | None = None
) -> dict[tuple[str, str | None], dict[str, tuple[float, float] | None]]:
    """{(vendor, scoring unit or None = all): {metric: 95% interval}}."""
    return {
        # Every metric is a key; one never measured (old grades) gets None.
        group: bootstrap_cis({m: list(metrics.get(m, {}).values()) for m in CI_METRICS})
        for group, metrics in (await _metric_values(db, run_id, intent)).items()
    }


@dataclass(frozen=True)
class IntentSummary:
    """One vendor on one kind of search."""

    intent: str
    vendor_id: str
    questions: int  # with at least one scored trial
    means: dict[str, float | None]  # CI_METRICS, over scored trials
    ci95: dict[str, tuple[float, float] | None]


async def intent_summary(db: AsyncSession, run_id: uuid.UUID) -> list[IntentSummary]:
    """Every (intent, vendor), or [] if the gold set has no intents."""
    out = []
    for intent in await run_intents(db, run_id):  # a handful: one query each is fine
        values = await _metric_values(db, run_id, intent)
        for (vendor_id, unit), metrics in sorted(values.items(), key=lambda item: item[0][0]):
            if unit is not None:
                continue  # only the vendor's total: an intent is the split here
            groups = {m: list(metrics.get(m, {}).values()) for m in CI_METRICS}
            out.append(
                IntentSummary(
                    intent=intent,
                    vendor_id=vendor_id,
                    questions=len(groups["f1"]),
                    means={
                        m: fmean(v for vs in g for v in vs) if g else None
                        for m, g in groups.items()
                    },
                    ci95=bootstrap_cis(groups),
                )
            )
    return out


@dataclass(frozen=True)
class VendorComparison:
    """Is vendor A better than vendor B on the same questions? A = the higher score."""

    better: str
    worse: str
    questions: int  # questions both vendors have a score for
    better_score: float  # means over those shared questions only
    worse_score: float
    difference: float  # better_score - worse_score, so never negative
    low: float  # interval for the difference
    high: float
    confidence: float  # of each interval, after the correction for several tests
    tests: int  # how many it corrects for: pairs, times the run's intents if one was chosen
    verdict: str  # "<better> better" if low > 0, else "no clear difference"


async def compare_vendors(
    db: AsyncSession,
    run_id: uuid.UUID,
    metric: str = "f1",
    scoring_unit: str | None = None,
    intent: str | None = None,
) -> list[VendorComparison]:
    """Every pair of vendors in a run, compared on one metric (paired bootstrap).

    ONE metric, chosen before looking: 6 pairs x 8 metrics would be 48 tests,
    and some would "win" by luck. The pairs of that metric are corrected
    together (Bonferroni): with 6 pairs, each interval is 99.2% instead of 95%,
    so the chance of ANY false win stays at most 5%.

    With an intent, the correction also counts the run's other intents. Whoever
    asks about one usually looks at all of them, and the code can't tell.
    """
    if metric not in CI_METRICS:
        raise ValueError(f"unknown metric {metric!r}; choose one of {', '.join(CI_METRICS)}")
    intents = await check_intent(db, run_id, intent)
    values = await _metric_values(db, run_id, intent)
    by_vendor = {
        vendor_id: metrics.get(metric, {})
        for (vendor_id, unit), metrics in values.items()
        if unit == scoring_unit
    }
    pairs = list(combinations(sorted(by_vendor), 2))
    tests = max(len(pairs), 1) * (1 if intent is None else len(intents))
    confidence = 1 - (1 - CONFIDENCE) / tests
    out = []
    for a, b in pairs:
        keys = sorted(by_vendor[a].keys() | by_vendor[b].keys())  # fixed order, as above
        result = paired_bootstrap_ci(
            [by_vendor[a].get(k, []) for k in keys],
            [by_vendor[b].get(k, []) for k in keys],
            confidence=confidence,
            resamples=paired_resamples(confidence),
        )
        if result is None:
            continue  # no question scored for both
        difference, low, high = result
        # Show the better vendor first, so the difference is positive. 0.0 - x, not
        # -x: negating an end that is exactly 0 gives -0.0, printed as "-0.000".
        if difference < 0:
            a, b, difference, low, high = b, a, -difference, 0.0 - high, 0.0 - low
        shared = sum(1 for k in keys if by_vendor[a].get(k) and by_vendor[b].get(k))
        out.append(
            VendorComparison(
                better=a,
                worse=b,
                questions=shared,
                better_score=_shared_mean(by_vendor[a], by_vendor[b]),
                worse_score=_shared_mean(by_vendor[b], by_vendor[a]),
                difference=difference,
                low=low,
                high=high,
                confidence=confidence,
                tests=tests,
                verdict=f"{a} better" if low > 0 else "no clear difference",
            )
        )
    return sorted(out, key=lambda c: -c.difference)


def _shared_mean(mine: dict[str, list[float]], other: dict[str, list[float]]) -> float:
    """Mean over trials, counting only questions the other vendor also has."""
    shared = [v for k, vs in mine.items() if other.get(k) for v in vs]
    return sum(shared) / len(shared)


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
    identical: int  # trials scored in both runs with the same grade
    different: list[tuple[str, str, int]]  # (question key, vendor, repeat) that differ
    only_in_a: int  # scored in run A, not in run B (e.g. replay miss)
    only_in_b: int


async def compare_scores(db: AsyncSession, run_a: uuid.UUID, run_b: uuid.UUID) -> ScoreComparison:
    """Pair the trials of two runs on (question, vendor, repeat) and compare scores.

    Used to prove replay is exact: same cassette + same frozen question + same
    scorer code must give the SAME numbers. So the comparison is exact float
    equality, not "close enough": any difference means something is not
    deterministic, which is a bug.

    A run graded before the rank metrics existed has none to compare. Then only
    P, R and F1 are compared: "not measured" is not "different".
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
        elif _same_grade(score_a, score_b):
            identical += 1
        else:
            different.append((key, vendor_id, repeat))
    return ScoreComparison(identical, different, only_a, only_b)


def _same_grade(a: Score, b: Score) -> bool:
    metrics = SCORE_METRICS
    if a.reciprocal_rank is not None and b.reciprocal_rank is not None:
        metrics += RANK_METRICS
    return all(getattr(a, m) == getattr(b, m) for m in metrics)


@dataclass(frozen=True)
class RankingStability:
    """How alike a vendor's result lists are. 1 = same pages, 0 = none shared."""

    vendor_id: str
    pairs: int  # pairs of responses to the same question
    url_overlap: float  # mean share of pages in common, order ignored
    rbo: float  # mean rank-biased overlap: the top ranks count more


async def ranking_stability(
    db: AsyncSession, run_a: uuid.UUID, run_b: uuid.UUID
) -> list[RankingStability]:
    """Per vendor: did run B return the same pages as run A?

    Needs no gold answer, so it can show a vendor change that has not moved
    the score yet. Pairs trials like compare_scores(); a trial that failed in
    either run is left out. A replay always gives 1.0: same recordings.
    """
    a, b = await _result_urls(db, run_a), await _result_urls(db, run_b)
    pairs = defaultdict(list)
    for key in a.keys() & b.keys():
        pairs[key[1]].append((a[key], b[key]))
    return _stability(pairs)


async def repeat_stability(db: AsyncSession, run_id: uuid.UUID) -> list[RankingStability]:
    """Per vendor: how alike are the repeats of one question WITHIN a run?

    This is the vendor's normal noise. A change between two runs means
    something only if it is bigger than this. Empty if the run has one repeat.
    """
    repeats = await db.scalar(select(func.max(Trial.repeat_index)).where(Trial.run_id == run_id))
    if (repeats or 0) < 2:
        return []  # don't load every response for nothing
    by_question = defaultdict(list)
    for (question_id, vendor_id, _), urls in (await _result_urls(db, run_id)).items():
        by_question[question_id, vendor_id].append(urls)
    pairs = defaultdict(list)
    for (_, vendor_id), responses in by_question.items():
        pairs[vendor_id] += combinations(responses, 2)
    return _stability(pairs)


@dataclass(frozen=True)
class ContentSummary:
    """What one vendor's responses contain, for one scoring unit (Score.md §4.9)."""

    vendor_id: str
    scoring_unit: str
    responses: int  # succeeded trials
    results: float  # mean results per response: the most `sites` can be
    sites: float  # mean distinct hosts per response. Descriptive: more isn't always better
    # Share of responses whose full text mentions EVERY gold name.
    # None for URL questions: their gold is a page, not something to read.
    answer_in_text: float | None
    answer_ci95: tuple[float, float] | None
    # List price of all finished calls / responses that contain the answer.
    # Failed calls count as paid, like usd_per_hit.
    usd_per_answer: float | None
    # Mean share of a question's constraints with evidence, over responses to
    # questions that have any. None = no such question.
    constraint_coverage: float | None
    constraint_ci95: tuple[float, float] | None
    # Mean distinct hosts among the results that contain the whole answer.
    # Not proof of independent sources: five sites can copy one text.
    answer_sites: float | None
    # Share of the same responses where ONE result has the answer and evidence
    # for every constraint. Never above constraint_coverage.
    one_result: float | None
    one_result_ci95: tuple[float, float] | None


async def content_summary(
    db: AsyncSession, run_id: uuid.UUID, intent: str | None = None
) -> list[ContentSummary]:
    """One row per (vendor, scoring unit), read from the recorded responses.

    Nothing is stored: any recorded run has these numbers, however old,
    without a replay.
    """
    questions = {
        q_id: (key, unit, gold, constraints)
        for q_id, key, unit, gold, constraints in await db.execute(
            select(
                Question.id,
                Question.key,
                Question.scoring_unit,
                Question.gold,
                Question.constraints,
            )
            .join(Trial, Trial.question_id == Question.id)
            .where(*_originals(run_id, intent))
        )
    }
    responses = defaultdict(lambda: defaultdict(list))  # [(vendor, unit)][question id]
    for (q_id, vendor_id, _), results in (await _results(db, run_id)).items():
        if q_id in questions:  # not a rephrasing, nor another intent
            responses[vendor_id, questions[q_id][1]][q_id].append(results)

    paid = {  # (vendor, unit) -> (finished calls, price of one)
        (vendor_id, unit): (calls, usd)
        for vendor_id, unit, calls, usd in await db.execute(
            select(Trial.vendor_id, Question.scoring_unit, func.count(), Vendor.usd_per_call)
            .join(Question, Question.id == Trial.question_id)
            .join(Vendor, Vendor.id == Trial.vendor_id)
            .where(
                *_originals(run_id, intent),
                Trial.status.in_([TrialStatus.SUCCEEDED, TrialStatus.FAILED]),
            )
            .group_by(Trial.vendor_id, Question.scoring_unit, Vendor.usd_per_call)
        )
    }

    out = []
    for (vendor_id, unit), by_question in sorted(responses.items()):
        lists = [results for repeats in by_question.values() for results in repeats]
        share = interval = usd_per_answer = coverage = coverage_ci = None
        answer_sites = one_result = one_result_ci = None
        if unit == ScoringUnit.ENTITIES:
            # Key order: the bootstrap draws positions (see _metric_values).
            ordered = sorted(by_question.items(), key=lambda item: questions[item[0]][0])
            found = [
                [float(answer_in_text(results, questions[q_id][2])) for results in repeats]
                for q_id, repeats in ordered
            ]
            covered = [
                [constraint_coverage(r, questions[q_id][2], questions[q_id][3]) for r in repeats]
                for q_id, repeats in ordered
                if questions[q_id][3]
            ]
            if covered:
                coverage = fmean(v for vs in covered for v in vs)
                coverage_ci = bootstrap_ci(covered)
                in_one = [
                    [
                        float(constraints_in_one_result(r, questions[q_id][2], questions[q_id][3]))
                        for r in repeats
                    ]
                    for q_id, repeats in ordered
                    if questions[q_id][3]
                ]
                one_result = fmean(v for vs in in_one for v in vs)
                one_result_ci = bootstrap_ci(in_one)
            answer_sites = fmean(
                distinct_sites([r.url for r in answering_results(results, questions[q_id][2])])
                for q_id, repeats in ordered
                for results in repeats
            )
            share, interval = fmean(v for vs in found for v in vs), bootstrap_ci(found)
            calls, usd = paid[vendor_id, unit]
            answers = sum(map(sum, found))
            if usd is not None and answers:
                usd_per_answer = float(usd) * calls / answers
        out.append(
            ContentSummary(
                vendor_id=vendor_id,
                scoring_unit=unit,
                responses=len(lists),
                results=fmean(len(results) for results in lists),
                sites=fmean(distinct_sites([r.url for r in results]) for results in lists),
                answer_in_text=share,
                answer_ci95=interval,
                usd_per_answer=usd_per_answer,
                constraint_coverage=coverage,
                constraint_ci95=coverage_ci,
                answer_sites=answer_sites,
                one_result=one_result,
                one_result_ci95=one_result_ci,
            )
        )
    return out


# The shares of a PhrasingSummary, in table order.
PHRASING_SHARES = ("original", "rephrased", "keywords", "questions", "worst", "agree")


def _mean_or_none(per_group: list[list[float]]) -> float | None:
    """Mean over all values, or None if no group has one (a style nobody wrote)."""
    values = [v for group in per_group for v in group]
    return fmean(values) if values else None


@dataclass(frozen=True)
class PhrasingSummary:
    """One vendor on questions asked in several wordings (Score.md §4.11).

    A group = an original question + its rephrasings. Every number is over the
    same groups, so the columns can be compared with each other.
    """

    vendor_id: str
    groups: int
    original: float  # hit@5 of the original wording
    rephrased: float  # hit@5 over all rephrasings
    # Share of groups where EVERY wording hits. Lower than `original` even by
    # pure luck (more wordings, more chances to miss): compare vendors on it.
    worst: float
    agree: float  # share of groups where all wordings hit or all miss
    url_overlap: float  # same pages as the original wording returned, 0 to 1
    # `rephrased` split by style; None = the gold set has none of that style.
    keywords: float | None  # hit@5 of rephrasings without a question mark
    questions: float | None  # hit@5 of rephrasings that are full questions
    ci95: dict[str, tuple[float, float] | None]  # for the six shares


async def phrasing_summary(
    db: AsyncSession, run_id: uuid.UUID, intent: str | None = None
) -> list[PhrasingSummary]:
    """Per vendor: does asking the same thing in other words change the result?

    Repeats are kept apart: wordings are compared within one repeat, so the
    definitions don't change with the number of repeats. A group counts for a
    vendor only where every wording has a score: a timeout is not a miss.
    """
    group_key = func.coalesce(Question.variant_of, Question.key)
    conditions = [Trial.run_id == run_id]
    if intent is not None:
        conditions.append(Question.intent == intent)  # rephrasings have their original's
    wordings = defaultdict(dict)  # group key -> {question id: is it the original?}
    is_question = {}  # question id -> does its text have a question mark?
    for q_id, key, variant_of, text in await db.execute(
        select(Question.id, group_key, Question.variant_of, Question.text)
        .join(Trial, Trial.question_id == Question.id)
        .where(*conditions)
        .distinct()
    ):
        wordings[key][q_id] = variant_of is None
        is_question[q_id] = "?" in text
    wordings = {key: ids for key, ids in sorted(wordings.items()) if len(ids) > 1}
    if not wordings:
        return []  # don't load every response for nothing

    hits = {
        (q_id, vendor_id, repeat): CI_METRICS["hit_at_5"](score)
        for q_id, vendor_id, repeat, score in await db.execute(
            select(Trial.question_id, Trial.vendor_id, Trial.repeat_index, Score)
            .join(Score, Score.trial_id == Trial.id)
            .where(Trial.run_id == run_id)
        )
    }
    urls = await _result_urls(db, run_id)
    repeats = sorted({repeat for _, _, repeat in hits})

    out = []
    for vendor_id in sorted({vendor_id for _, vendor_id, _ in hits}):
        # One list per group: the bootstrap draws whole groups, because the
        # wordings of one question are not independent questions.
        values = {name: [] for name in PHRASING_SHARES}
        overlaps = []
        for ids in wordings.values():
            group = {name: [] for name in values}
            for repeat in repeats:
                scored = {q: hits.get((q, vendor_id, repeat)) for q in ids}
                if None in scored.values():
                    continue
                [original] = [q for q, is_original in ids.items() if is_original]
                others = [q for q in ids if q != original]
                group["original"].append(scored[original])
                group["rephrased"] += [scored[q] for q in others]
                group["questions"] += [scored[q] for q in others if is_question[q]]
                group["keywords"] += [scored[q] for q in others if not is_question[q]]
                group["worst"].append(min(scored.values()))
                group["agree"].append(float(len(set(scored.values())) == 1))
                overlaps += [
                    url_overlap(urls[original, vendor_id, repeat], urls[q, vendor_id, repeat])
                    for q in others
                ]
            if group["original"]:
                for name, found in group.items():
                    values[name].append(found)
        if not overlaps:
            continue  # no group with every wording scored
        out.append(
            PhrasingSummary(
                vendor_id=vendor_id,
                groups=len(values["original"]),
                **{name: _mean_or_none(lists) for name, lists in values.items()},
                url_overlap=fmean(overlaps),
                ci95=bootstrap_cis(values),
            )
        )
    return out


async def _result_urls(
    db: AsyncSession, run_id: uuid.UUID
) -> dict[tuple[uuid.UUID, str, int], list[str]]:
    """{(question, vendor, repeat): result URLs in rank order}, succeeded trials only."""
    return {key: [r.url for r in results] for key, results in (await _results(db, run_id)).items()}


async def _results(
    db: AsyncSession, run_id: uuid.UUID
) -> dict[tuple[uuid.UUID, str, int], list[SearchResult]]:
    """{(question, vendor, repeat): parsed results}, succeeded trials only."""
    rows = await db.execute(
        select(Trial.question_id, Trial.vendor_id, Trial.repeat_index, Cassette.response_body)
        .join(Cassette, Cassette.id == Trial.cassette_id)
        .where(Trial.run_id == run_id, Trial.status == TrialStatus.SUCCEEDED)
    )
    return {
        (question_id, vendor_id, repeat): get_adapter(vendor_id).parse_response(json.loads(body))
        for question_id, vendor_id, repeat, body in rows
    }


def _stability(pairs: dict[str, list[tuple[list[str], list[str]]]]) -> list[RankingStability]:
    return [
        RankingStability(
            vendor_id=vendor_id,
            pairs=len(lists),
            url_overlap=fmean(url_overlap(a, b) for a, b in lists),
            rbo=fmean(rbo(a, b) for a, b in lists),
        )
        for vendor_id, lists in sorted(pairs.items())
        if lists
    ]


# ---------------------------------------------------------------------------
# Text output for scripts
# ---------------------------------------------------------------------------


def _num(x: float | None) -> str:
    return "-" if x is None else f"{x:.3f}"


def _ci(interval: tuple[float, float] | None) -> str:
    return "-" if interval is None else f"{interval[0]:.2f}-{interval[1]:.2f}"


def _tokens(chars: float | None) -> str:
    return "-" if chars is None else f"{chars / CHARS_PER_TOKEN:.0f}"


def stability_text(rows: list[RankingStability], title: str) -> str:
    """The ranking-stability table, or "" if there is nothing to compare."""
    if not rows:
        return ""
    lines = [title, f"{'vendor':<10} {'pairs':>6} {'overlap':>8} {'RBO':>6}"]
    lines += [
        f"{r.vendor_id:<10} {r.pairs:>6} {_num(r.url_overlap):>8} {_num(r.rbo):>6}" for r in rows
    ]
    return "\n".join(lines)


def content_text(rows: list[ContentSummary], summary: list[VendorSummary]) -> str:
    """The response-content table, or "" if no trial succeeded."""
    if not rows:
        return ""
    # Size next to the share: a longer text has more chances to hold the answer.
    chars = {(r.vendor_id, r.scoring_unit): r.context_chars for r in summary}
    lines = [
        "What the responses contain (full text, no cut):",
        f"{'vendor':<10} {'unit':<9} {'sites':>9} {'with answer':>11} "
        f"{'answer in text':>14} {'95% CI':>10} {'~tokens':>8} {'$/answer':>10}",
    ]
    for r in rows:
        sites = f"{r.sites:.1f}/{round(r.results, 1):g}"  # of the results returned
        usd = "-" if r.usd_per_answer is None else f"{r.usd_per_answer:.4f}"
        lines.append(
            f"{r.vendor_id:<10} {r.scoring_unit:<9} {sites:>9} "
            f"{'-' if r.answer_sites is None else f'{r.answer_sites:.1f}':>11} "
            f"{_num(r.answer_in_text):>14} {_ci(r.answer_ci95):>10} "
            f"{_tokens(chars.get((r.vendor_id, r.scoring_unit))):>8} {usd:>10}"
        )
    lines.append(
        "answer in text = every gold name appears: the most an LLM could answer, not what it will."
    )
    lines.append(
        "with answer = sites whose result contains the whole answer; they may share a source."
    )
    constrained = [r for r in rows if r.constraint_coverage is not None]
    if constrained:
        lines += [
            "",
            "Constraint coverage (share of each question's conditions with evidence):",
            f"{'vendor':<10} {'coverage':>8} {'95% CI':>10} {'all in one':>10} {'95% CI':>10}",
        ]
        lines += [
            f"{r.vendor_id:<10} {_num(r.constraint_coverage):>8} {_ci(r.constraint_ci95):>10} "
            f"{_num(r.one_result):>10} {_ci(r.one_result_ci95):>10}"
            for r in constrained
        ]
        lines.append(
            "evidence = one result with both the answer and the condition's words. "
            "all in one = a single result has evidence for every condition."
        )
    return "\n".join(lines)


def phrasing_text(rows: list[PhrasingSummary]) -> str:
    """The rephrasing table, or "" if the gold set has no rephrasings."""
    if not rows:
        return ""
    lines = [
        "The same question in other words (hit@5, 95% intervals in brackets):",
        f"{'vendor':<10} {'groups':>6} {'original':>17} {'rephrased':>17} "
        f"{'keywords':>17} {'questions':>17} {'every wording':>17} {'agree':>17} {'overlap':>8}",
    ]
    for r in rows:
        cells = " ".join(
            f"{f'{_num(getattr(r, m))} ({_ci(r.ci95[m])})':>17}" for m in PHRASING_SHARES
        )
        lines.append(f"{r.vendor_id:<10} {r.groups:>6} {cells} {_num(r.url_overlap):>8}")
    lines.append(
        "rephrased = keywords (no question mark) and questions together. "
        "every wording is below original by luck alone: compare it between vendors. "
        "agree also counts groups where every wording missed."
    )
    return "\n".join(lines)


def intent_text(rows: list[IntentSummary], run_id: uuid.UUID) -> str:
    """The per-intent table, or "" if the gold set has no intents."""
    if not rows:
        return ""
    lines = [
        "By intent (means, and 95% intervals in brackets):",
        f"{'intent':<16} {'vendor':<10} {'questions':>9} {'hit@1':>17} {'hit@5':>17} "
        f"{'nDCG@5':>17}",
    ]
    for r in rows:
        cells = " ".join(
            f"{f'{_num(r.means[m])} ({_ci(r.ci95[m])})':>17}"
            for m in ("hit_at_1", "hit_at_5", "ndcg_at_5")
        )
        lines.append(f"{r.intent:<16} {r.vendor_id:<10} {r.questions:>9} {cells}")
    lines.append(
        f"Is one really better? searchdrift run compare-vendors {run_id} "
        "--metric <one> --intent <one>"
    )
    return "\n".join(lines)


async def _rephrasings(db: AsyncSession, run_id: uuid.UUID) -> int:
    return await db.scalar(
        select(func.count(func.distinct(Trial.question_id)))
        .join(Question, Question.id == Trial.question_id)
        .where(Trial.run_id == run_id, Question.variant_of.is_not(None))
    )


async def report_text(db: AsyncSession, run_id: uuid.UUID, intent: str | None = None) -> str:
    """The per-vendor tables + failure lines of a run, as printable text."""
    await check_intent(db, run_id, intent)
    summary = await vendor_summary(db, run_id, intent)
    title = f"Report for run {run_id}"
    if intent is not None:
        title += f", intent {intent} only (repeats and failures: the whole run)"
    lines = [title]
    if rephrasings := await _rephrasings(db, run_id):
        lines.append(
            f"{rephrasings} rephrased questions are left out of every average; "
            "they have their own table."
        )
    lines += [
        f"{'vendor':<10} {'unit':<9} {'trials':>6} {'ok':>4} {'fail':>4} {'skip':>4} "
        f"{'P':>6} {'R':>6} {'F1':>6} {'hit@1':>6} {'hit@3':>6} {'hit@5':>6} "
        f"{'MRR':>6} {'nDCG@5':>6}",
    ]
    for r in summary:
        lines.append(
            f"{r.vendor_id:<10} {r.scoring_unit or 'ALL':<9} {r.trials:>6} {r.succeeded:>4} "
            f"{r.failed:>4} {r.skipped:>4} {_num(r.precision):>6} {_num(r.recall):>6} "
            f"{_num(r.f1):>6} {_num(r.hit_at_1):>6} {_num(r.hit_at_3):>6} "
            f"{_num(r.hit_at_5):>6} {_num(r.mrr):>6} {_num(r.ndcg_at_5):>6}"
        )
    lines += [
        "",
        f"{CONFIDENCE:.0%} confidence intervals (bootstrap over questions, {RESAMPLES} resamples):",
        f"{'vendor':<10} {'unit':<9} " + " ".join(f"{name:>9}" for name in CI_LABELS),
    ]
    for r in summary:
        lines.append(
            f"{r.vendor_id:<10} {r.scoring_unit or 'ALL':<9} "
            + " ".join(f"{_ci(r.ci95.get(m)):>9}" for m in CI_METRICS)
        )
    lines += [
        "",
        f"{'vendor':<10} {'unit':<9} {'ok %':>6} {'p50 ms':>7} {'p95 ms':>7} "
        f"{'~tokens':>8} {'~to answer':>10} {'$/hit':>10}",
    ]
    for r in summary:
        p50, p95 = (
            "-" if ms is None else f"{ms:.0f}" for ms in (r.p50_latency_ms, r.p95_latency_ms)
        )
        ok = "-" if r.success_rate is None else f"{100 * r.success_rate:.1f}"
        usd = "-" if r.usd_per_hit is None else f"{r.usd_per_hit:.4f}"
        lines.append(
            f"{r.vendor_id:<10} {r.scoring_unit or 'ALL':<9} {ok:>6} {p50:>7} {p95:>7} "
            f"{_tokens(r.context_chars):>8} {_tokens(r.chars_to_answer):>10} {usd:>10}"
        )
    by_intent = intent_text(await intent_summary(db, run_id), run_id) if intent is None else ""
    if by_intent:
        lines += ["", by_intent]
    content = content_text(await content_summary(db, run_id, intent), summary)
    if content:
        lines += ["", content]
    phrasing = phrasing_text(await phrasing_summary(db, run_id, intent))
    if phrasing:
        lines += ["", phrasing]
    noise = stability_text(
        await repeat_stability(db, run_id), "Same pages between repeats (normal noise):"
    )
    if noise:
        lines += ["", noise]
    for f in await failures(db, run_id):
        lines.append(f"  FAILED {f.vendor_id}: {f.count} × {f.error_kind} (e.g. {f.example})")
    lines += [
        "",
        "Means are over scored trials; URL questions cap precision at 1/k (Score.md §10).",
        f"~tokens = characters / {CHARS_PER_TOKEN}. ~to answer: only trials that found one.",
        "1.00-1.00 = all right, not certain. Overlapping intervals settle nothing: "
        f"searchdrift run compare-vendors {run_id} --metric <one>",
    ]
    if any(r.f1 is not None and r.mrr is None for r in summary):
        lines.append(
            "'-' in the ranking and token columns: graded before they existed. "
            f"Free fix: searchdrift run replay {run_id}"
        )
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


def vendor_comparison_text(
    rows: list[VendorComparison], metric: str, unit: str | None, intent: str | None = None
) -> str:
    """The pairwise table, best difference first."""
    if not rows:
        return "Nothing to compare: the run needs 2+ vendors with scores for this metric."
    label = CI_LABELS[list(CI_METRICS).index(metric)]
    which = f"{unit or 'all'} questions" + (f", intent {intent}" if intent else "")
    corrected = f"{rows[0].tests} tests (pairs × intents)" if intent else f"{len(rows)} pairs"
    lines = [
        f"Paired comparison on {label}, {which} "
        f"({rows[0].confidence:.1%} intervals: 95% across {corrected}, "
        f"{paired_resamples(rows[0].confidence)} resamples):",
        f"{'better':<10} {'worse':<10} {'questions':>9} {'scores':>13} "
        f"{'difference':>10} {'interval':>15}  verdict",
    ]
    for c in rows:
        lines.append(
            f"{c.better:<10} {c.worse:<10} {c.questions:>9} "
            f"{c.better_score:>6.3f} {c.worse_score:>6.3f} {c.difference:>+10.3f} "
            f"{c.low:>+7.3f}..{c.high:<+6.3f}  {c.verdict}"
        )
    lines.append(
        '"no clear difference": these questions cannot tell them apart. Not proof they are equal.'
    )
    return "\n".join(lines)
