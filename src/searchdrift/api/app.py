"""FastAPI application: the control plane.

A thin front door over pipeline.py, like the CLI. The API never calls a
vendor: POST /runs only CREATES a run (pending trials); a worker executes it
(`searchdrift worker`, or `searchdrift run execute RUN_ID`).

Run locally:  uv run uvicorn searchdrift.api.app:app --reload
Docs:         http://localhost:8000/docs
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from decimal import Decimal
from typing import Annotated

from fastapi import FastAPI, Header, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from searchdrift import pipeline
from searchdrift.config import get_settings
from searchdrift.db import DB, make_engine, make_sessionmaker
from searchdrift.enums import RunMode, RunStatus, ScoringUnit
from searchdrift.report import (
    Metric,
    RankingStability,
    VendorComparison,
    compare_scores,
    compare_vendors,
    failures,
    ranking_stability,
    repeat_stability,
    vendor_summary,
)
from searchdrift.runner import RunError


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Startup: create the connection pool once, share it across all requests.
    engine = make_engine(get_settings().database_url)
    app.state.engine = engine
    app.state.sessionmaker = make_sessionmaker(engine)
    yield
    # Shutdown: close every pooled connection cleanly.
    await engine.dispose()


app = FastAPI(title="SearchDrift", lifespan=lifespan)


# Pipeline errors → HTTP status. Starlette picks the handler by the
# exception's class hierarchy, so NotFoundError never falls into RunError's.
@app.exception_handler(pipeline.NotFoundError)
async def _not_found(request: Request, exc: pipeline.NotFoundError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_404_NOT_FOUND)


@app.exception_handler(pipeline.ConflictError)
async def _conflict(request: Request, exc: pipeline.ConflictError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_409_CONFLICT)


@app.exception_handler(RunError)
async def _run_error(request: Request, exc: RunError) -> JSONResponse:
    # Well-formed JSON asking for something we can't do (draft gold set,
    # unknown vendor, budget too small): 422, the client must change the request.
    return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)


@app.get("/health")
async def health(request: Request, response: Response) -> dict[str, str]:
    """200 if the API can reach Postgres, 503 if not.

    Load balancers and orchestrators call endpoints like this to decide
    whether to send traffic to this process.
    """
    try:
        async with request.app.state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:  # any DB failure means "not healthy"; details go to logs later
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unhealthy", "database": "unreachable"}
    return {"status": "ok", "database": "ok"}


# ---------------------------------------------------------------------------
# Gold sets and vendors (read-only: the YAML files are the source of truth)
# ---------------------------------------------------------------------------


@app.get("/goldsets")
async def list_gold_sets(db: DB) -> list[pipeline.GoldSetInfo]:
    return await pipeline.list_gold_sets(db)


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


@app.get("/vendors")
async def list_vendors(db: DB) -> list[VendorOut]:
    return [
        VendorOut(**asdict(v), credits_left=v.credits_left) for v in await pipeline.list_vendors(db)
    ]


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


class EstimateOut(BaseModel):
    gold_set_version: int
    questions: int
    repeats: int
    vendors: list[pipeline.VendorEstimate]
    total_usd: Decimal | None
    min_minutes: float
    over_budget: list[str]


@app.post("/runs/estimate")
async def estimate_run(body: pipeline.RunRequest, db: DB) -> EstimateOut:
    """What a live run would spend. Spends nothing."""
    gold_set, config = await pipeline.plan_live_run(db, body)
    estimate = await pipeline.estimate_run(db, gold_set, config)
    return EstimateOut(
        **asdict(estimate),
        total_usd=estimate.total_usd,
        min_minutes=estimate.min_minutes,
        over_budget=estimate.over_budget,
    )


class CreateRunBody(pipeline.RunRequest):
    # Required: HTTP can't ask "are you sure?", so the caller states its limit
    # and the server refuses (409) a run whose estimate is above it.
    max_usd: Decimal = Field(ge=0)


@app.post("/runs", status_code=status.HTTP_201_CREATED)
async def create_run(
    body: CreateRunBody,
    db: DB,
    response: Response,
    idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
) -> pipeline.RunInfo:
    """Create a pending live run. Executes nothing (a worker does).

    Header `Idempotency-Key`: retrying with the same key and body returns the
    same run (200) instead of creating a second one (201).
    """
    request = pipeline.RunRequest(**body.model_dump(exclude={"max_usd"}))
    run, created = await pipeline.create_live_run(
        db, request, max_usd=body.max_usd, idempotency_key=idempotency_key
    )
    # Commit BEFORE answering: a client that got 201 must find the run on its
    # next request, even if something failed after the response was sent.
    await db.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return await pipeline.get_run(db, run.id)


@app.get("/runs")
async def list_runs(
    db: DB,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    mode: RunMode | None = None,
    status: RunStatus | None = None,
) -> list[pipeline.RunListItem]:
    """Past runs, newest first."""
    return await pipeline.list_runs(db, limit, mode, status)


@app.get("/runs/{run_id}")
async def get_run(run_id: uuid.UUID, db: DB) -> pipeline.RunInfo:
    return await pipeline.get_run(db, run_id)


class ReportOut(BaseModel):
    run_id: uuid.UUID
    vendors: list[dict]
    failures: list[dict]
    repeat_stability: list[RankingStability]  # empty if the run has one repeat


@app.get("/runs/{run_id}/report")
async def run_report(run_id: uuid.UUID, db: DB) -> ReportOut:
    """Per-vendor metrics (by scoring unit; scoring_unit null = all) and failures."""
    await pipeline.get_run(db, run_id)  # 404 instead of an empty report
    return ReportOut(
        run_id=run_id,
        vendors=[asdict(r) for r in await vendor_summary(db, run_id)],
        failures=[asdict(f) for f in await failures(db, run_id)],
        repeat_stability=await repeat_stability(db, run_id),
    )


class CompareOut(BaseModel):
    identical: int
    different: list[tuple[str, str, int]]
    only_in_a: int
    only_in_b: int
    ranking_stability: list[RankingStability]


@app.get("/runs/{run_id}/vendor-comparison")
async def run_vendor_comparison(
    run_id: uuid.UUID, db: DB, metric: Metric = Metric.f1, unit: ScoringUnit | None = None
) -> list[VendorComparison]:
    """Every pair of vendors on ONE metric (paired bootstrap, corrected for the pairs).

    unit: only that question type; empty = all questions.
    """
    await pipeline.get_run(db, run_id)
    return await compare_vendors(db, run_id, metric, unit)


@app.get("/runs/{run_a}/compare/{run_b}")
async def compare_runs(run_a: uuid.UUID, run_b: uuid.UUID, db: DB) -> CompareOut:
    """Pair the two runs' trials: scores compared exactly, and how alike the pages are."""
    await pipeline.get_run(db, run_a)
    await pipeline.get_run(db, run_b)
    return CompareOut(
        **asdict(await compare_scores(db, run_a, run_b)),
        ranking_stability=await ranking_stability(db, run_a, run_b),
    )
