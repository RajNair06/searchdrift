"""JSON shapes shared by the HTTP API and the CLI's `--json`.

One definition, so `searchdrift run report RUN_ID --json` prints exactly what
`GET /runs/{id}/report` returns: a script can switch between the two
without changing its parser.
"""

import uuid
from dataclasses import asdict
from decimal import Decimal

from pydantic import BaseModel
from pydantic_core import to_json
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift import pipeline
from searchdrift.report import (
    ContentSummary,
    IntentSummary,
    PhrasingSummary,
    RankingStability,
    check_intent,
    compare_scores,
    content_summary,
    failures,
    intent_summary,
    phrasing_summary,
    ranking_stability,
    repeat_stability,
    vendor_summary,
)


class VendorOut(BaseModel):
    id: str
    enabled: bool
    credits_per_call: int
    usd_per_call: Decimal | None
    budget_credits: int
    budget_period: str
    credits_used: int
    credits_left: int
    rate_limit_per_min: int


def vendor_views(rows: list[pipeline.VendorStatus]) -> list[VendorOut]:
    # credits_left is a property, so asdict() leaves it out.
    return [VendorOut(**asdict(v), credits_left=v.credits_left) for v in rows]


class EstimateOut(BaseModel):
    gold_set_version: int
    questions: int
    repeats: int
    vendors: list[pipeline.VendorEstimate]
    total_usd: Decimal | None
    min_minutes: float
    over_budget: list[str]


def estimate_view(estimate: pipeline.RunEstimate) -> EstimateOut:
    return EstimateOut(
        **asdict(estimate),
        total_usd=estimate.total_usd,
        min_minutes=estimate.min_minutes,
        over_budget=estimate.over_budget,
    )


class ReportOut(BaseModel):
    run_id: uuid.UUID
    vendors: list[dict]
    failures: list[dict]
    intents: list[IntentSummary]  # empty if the gold set has no intents
    content: list[ContentSummary]  # by scoring unit, no total row
    phrasing: list[PhrasingSummary]  # empty if the gold set has no rephrasings
    repeat_stability: list[RankingStability]  # empty if the run has one repeat


async def report_view(
    db: AsyncSession, run_id: uuid.UUID, intent: str | None = None
) -> ReportOut:
    """Per-vendor metrics (by scoring unit; scoring_unit null = all) and failures.

    intent: `vendors`, `content` and `phrasing` cover only that intent; the rest stays whole.
    """
    await check_intent(db, run_id, intent)
    return ReportOut(
        run_id=run_id,
        vendors=[asdict(r) for r in await vendor_summary(db, run_id, intent)],
        failures=[asdict(f) for f in await failures(db, run_id)],
        intents=await intent_summary(db, run_id),
        content=await content_summary(db, run_id, intent),
        phrasing=await phrasing_summary(db, run_id, intent),
        repeat_stability=await repeat_stability(db, run_id),
    )


class CompareOut(BaseModel):
    identical: int
    different: list[tuple[str, str, int]]
    only_in_a: int
    only_in_b: int
    ranking_stability: list[RankingStability]


async def compare_view(db: AsyncSession, run_a: uuid.UUID, run_b: uuid.UUID) -> CompareOut:
    """Two runs' trials paired: scores compared exactly, and how alike the pages are."""
    return CompareOut(
        **asdict(await compare_scores(db, run_a, run_b)),
        ranking_stability=await ranking_stability(db, run_a, run_b),
    )


def dump_json(value: object) -> str:
    """Pydantic models, dataclasses and lists of them as indented JSON.

    Encoded like FastAPI encodes them: UUIDs and datetimes as strings, and
    Decimal as a string too, so a price stays exact.
    """
    return to_json(value, indent=2).decode()
