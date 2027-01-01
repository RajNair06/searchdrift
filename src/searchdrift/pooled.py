"""Pooled recall: credit for good pages that the gold answer doesn't list.

A URL question's gold answer names one or a few pages. A vendor that returns
ANOTHER good page (a mirror, the same docs under a new path) gets no credit for
it. Pooling fixes that (the method TREC uses):

  1. The pool of a question = every distinct page any vendor returned for it
     in one run.
  2. Each page is relevant if it matches the gold answer, or if a person
     labelled it relevant (`searchdrift label`). Labels are kept per
     (question, page), so a page is never judged twice.
  3. A trial's pooled recall = relevant pages it returned / relevant pages in
     the pool. A vendor's = the mean over its trials.

It is RELATIVE: one vendor finding a new good page lowers everyone else's
pooled recall. So it compares vendors within one run and is never a drift
metric (Score.md §4.8). URL questions only: an entity answer is fixed.
"""

import json
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import fmean

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.enums import ScoringUnit, TrialStatus
from searchdrift.models import Cassette, HumanLabel, Question, Score, Trial
from searchdrift.scoring import canonical_url, url_matches
from searchdrift.stats import bootstrap_ci
from searchdrift.vendors import get_adapter

TEXT_SHOWN = 300  # characters of a page's text shown to the person labelling it


@dataclass
class PoolPage:
    url: str  # canonical: the page's identity
    shown_url: str  # as the first vendor wrote it, to open in a browser
    title: str
    text: str
    vendors: list[str]  # who returned it
    relevant: bool | None  # None = nobody has judged it yet
    source: str  # "gold" (matches the gold answer), "label" (a person), "unlabeled"


@dataclass
class PoolTrial:
    vendor_id: str
    urls: frozenset[str]  # canonical pages it returned
    gold_recall: float | None  # Score.recall, for comparison


@dataclass
class PoolQuestion:
    question_id: uuid.UUID
    key: str
    text: str
    gold: list[dict]
    pages: dict[str, PoolPage] = field(default_factory=dict)  # canonical url → page
    trials: list[PoolTrial] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Every page judged: only then is pooled recall defined."""
        return all(p.relevant is not None for p in self.pages.values())

    @property
    def relevant(self) -> set[str]:
        return {url for url, p in self.pages.items() if p.relevant}


async def build_pools(db: AsyncSession, run_id: uuid.UUID) -> list[PoolQuestion]:
    """The pool of every URL question in the run, with each page's relevance."""
    rows = await db.execute(
        select(Question, Trial.vendor_id, Cassette.response_body, Score.recall)
        .join(Trial, Trial.question_id == Question.id)
        .join(Cassette, Cassette.id == Trial.cassette_id)
        .outerjoin(Score, Score.trial_id == Trial.id)
        .where(
            Trial.run_id == run_id,
            Trial.status == TrialStatus.SUCCEEDED,
            Question.scoring_unit == ScoringUnit.URLS,
            # A rephrasing would ask a person to judge the same pages again.
            Question.variant_of.is_(None),
        )
        .order_by(Question.key, Trial.vendor_id, Trial.repeat_index)
    )
    pools: dict[uuid.UUID, PoolQuestion] = {}
    for question, vendor_id, body, gold_recall in rows:
        pool = pools.setdefault(
            question.id, PoolQuestion(question.id, question.key, question.text, question.gold)
        )
        urls = set()
        for result in get_adapter(vendor_id).parse_response(json.loads(body)):
            url = canonical_url(result.url)
            urls.add(url)
            page = pool.pages.setdefault(
                url, PoolPage(url, result.url, result.title, result.text[:TEXT_SHOWN], [], None, "")
            )
            if vendor_id not in page.vendors:
                page.vendors.append(vendor_id)
        pool.trials.append(PoolTrial(vendor_id, frozenset(urls), gold_recall))

    labels = await _labels(db, list(pools))
    for pool in pools.values():
        for page in pool.pages.values():
            if any(url_matches(page.shown_url, item) for item in pool.gold):
                page.relevant, page.source = True, "gold"
            elif (pool.question_id, page.url) in labels:
                page.relevant, page.source = labels[pool.question_id, page.url], "label"
            else:
                page.source = "unlabeled"
    return list(pools.values())


async def _labels(db: AsyncSession, question_ids: list[uuid.UUID]) -> dict:
    rows = await db.execute(
        select(HumanLabel.question_id, HumanLabel.url, HumanLabel.relevant).where(
            HumanLabel.question_id.in_(question_ids)
        )
    )
    return {(question_id, url): relevant for question_id, url, relevant in rows}


async def save_label(db: AsyncSession, question_id: uuid.UUID, url: str, relevant: bool) -> None:
    """Record (or correct) a person's verdict on one page. Doesn't commit."""
    unit = await db.scalar(select(Question.scoring_unit).where(Question.id == question_id))
    if unit is None:
        raise LookupError(f"no question {question_id}")
    if unit != ScoringUnit.URLS:
        raise ValueError("only URL questions have pages to label")
    stmt = insert(HumanLabel).values(
        question_id=question_id, url=canonical_url(url), relevant=relevant
    )
    await db.execute(
        stmt.on_conflict_do_update(
            constraint="uq_human_labels_question_url",
            set_={"relevant": stmt.excluded.relevant, "labeled_at": func.now()},
        )
    )


def unlabeled(pools: list[PoolQuestion]) -> list[tuple[PoolQuestion, PoolPage]]:
    """Pages that still need a person's verdict, question by question."""
    return [(q, p) for q in pools for p in q.pages.values() if p.relevant is None]


def labelled(pools: list[PoolQuestion]) -> list[tuple[PoolQuestion, PoolPage]]:
    """Pages a person judged. Not gold matches: a label can't override those."""
    return [(q, p) for q in pools for p in q.pages.values() if p.source == "label"]


@dataclass(frozen=True)
class VendorPooledRecall:
    vendor_id: str
    questions: int  # complete questions this vendor answered
    gold_recall: float | None  # mean Score.recall on the same trials
    pooled_recall: float
    ci95: tuple[float, float] | None
    extra_pages: int  # relevant pages it found that the gold answer doesn't list


@dataclass(frozen=True)
class PooledReport:
    vendors: list[VendorPooledRecall]
    questions: int  # URL questions in the run
    complete: int  # of those, every page judged
    no_relevant_page: int  # complete, but no vendor returned a relevant page
    unlabeled_pages: int


def pooled_recall(pools: list[PoolQuestion]) -> PooledReport:
    """Pooled recall per vendor, over the questions whose pool is fully judged.

    A question with an unjudged page is left out (its recall is unknown), and
    so is one where nobody found a relevant page (0 / 0).
    """
    per_vendor = defaultdict(lambda: defaultdict(list))  # vendor → question → [recall]
    gold = defaultdict(list)
    extra = defaultdict(set)
    usable = [q for q in pools if q.complete and q.relevant]
    for q in usable:
        relevant = q.relevant
        labelled = {u for u in relevant if q.pages[u].source == "label"}
        for t in q.trials:
            per_vendor[t.vendor_id][q.key].append(len(t.urls & relevant) / len(relevant))
            if t.gold_recall is not None:
                gold[t.vendor_id].append(t.gold_recall)
            extra[t.vendor_id] |= {(q.key, u) for u in t.urls & labelled}
    vendors = [
        VendorPooledRecall(
            vendor_id=v,
            questions=len(by_q),
            gold_recall=fmean(gold[v]) if gold[v] else None,
            pooled_recall=fmean(x for xs in by_q.values() for x in xs),
            ci95=bootstrap_ci(list(by_q.values())),
            extra_pages=len(extra[v]),
        )
        for v, by_q in sorted(per_vendor.items())
    ]
    complete = [q for q in pools if q.complete]
    return PooledReport(
        vendors=vendors,
        questions=len(pools),
        complete=len(complete),
        no_relevant_page=sum(1 for q in complete if not q.relevant),
        unlabeled_pages=len(unlabeled(pools)),
    )


def pooled_text(report: PooledReport, run_id: uuid.UUID) -> str:
    lines = [
        f"Pooled recall, URL questions: {report.complete} of {report.questions} fully labelled"
        + (f", {report.no_relevant_page} with no relevant page" if report.no_relevant_page else "")
    ]
    if report.unlabeled_pages:
        lines.append(
            f"{report.unlabeled_pages} pages still need a label: searchdrift label {run_id}"
        )
    if not report.vendors:
        lines.append("Nothing to show yet: no question is fully labelled.")
        return "\n".join(lines)
    lines.append(
        f"{'vendor':<10} {'questions':>9} {'gold recall':>11} {'pooled recall':>13} "
        f"{'95% interval':>12} {'extra pages':>11}"
    )
    for v in report.vendors:
        ci = "-" if v.ci95 is None else f"{v.ci95[0]:.2f}-{v.ci95[1]:.2f}"
        gold = "-" if v.gold_recall is None else f"{v.gold_recall:.3f}"
        lines.append(
            f"{v.vendor_id:<10} {v.questions:>9} {gold:>11} {v.pooled_recall:>13.3f} "
            f"{ci:>12} {v.extra_pages:>11}"
        )
    lines += [
        "pooled recall = relevant pages it returned / relevant pages ANY vendor returned.",
        "extra pages = relevant pages the gold answer doesn't list (labelled by a person).",
        "Relative: another vendor's good page lowers this one's score. Compare within a run;",
        "never use it to track a vendor over time.",
    ]
    return "\n".join(lines)
