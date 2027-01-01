"""API endpoints, in-process (httpx ASGITransport), on the test's rolled-back session."""

from collections.abc import AsyncIterator
from decimal import Decimal

import httpx
import pytest
from test_runner import _gold_set, _vendors

from searchdrift.api.app import app
from searchdrift.db import get_db


@pytest.fixture
async def client(db) -> AsyncIterator[httpx.AsyncClient]:
    """Every request uses the test's session, so all its writes roll back."""

    async def test_db():
        yield db

    app.dependency_overrides[get_db] = test_db
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _body(version: int, **extra) -> dict:
    return {"goldset": version, "vendors": ["tavily"], "max_usd": "1.00", **extra}


async def test_vendors_show_cost_and_credits_left(db, client):
    await _vendors(db, "tavily", credits_left=40, credits_per_call=1, usd_per_call="0.008")

    resp = await client.get("/vendors")

    assert resp.status_code == 200
    tavily = next(v for v in resp.json() if v["id"] == "tavily")
    assert tavily["credits_left"] == 40
    assert Decimal(tavily["usd_per_call"]) == Decimal("0.008")  # exact: Decimal travels as a string


async def test_estimate_spends_nothing(db, client):
    await _vendors(db, "tavily", usd_per_call="0.01")
    await _gold_set(db, 77901)

    resp = await client.post("/runs/estimate", json={"goldset": 77901, "vendors": ["tavily"]})

    assert resp.status_code == 200
    assert Decimal(resp.json()["total_usd"]) == Decimal("0.02")  # 2 questions × $0.01


async def test_create_run_is_idempotent(db, client):
    await _vendors(db, "tavily")
    await _gold_set(db, 77902)
    headers = {"Idempotency-Key": "api-77902"}

    first = await client.post("/runs", json=_body(77902), headers=headers)
    retry = await client.post("/runs", json=_body(77902), headers=headers)
    other = await client.post("/runs", json=_body(77902, repeats=3), headers=headers)

    assert first.status_code == 201
    assert first.json()["status"] == "pending"  # created, not executed
    assert first.json()["trials"]["pending"] == 2
    assert (retry.status_code, retry.json()["id"]) == (200, first.json()["id"])
    assert other.status_code == 409


async def test_create_run_guards(db, client):
    await _vendors(db, "tavily", usd_per_call="0.01")
    await _gold_set(db, 77903)

    no_limit = await client.post("/runs", json={"goldset": 77903, "vendors": ["tavily"]})
    too_cheap = await client.post("/runs", json=_body(77903, max_usd="0.01"))  # needs 0.02
    typo = await client.post("/runs", json=_body(77903, repeat=2))
    no_goldset = await client.post("/runs", json=_body(1_000_000))

    assert no_limit.status_code == 422  # max_usd is required
    assert too_cheap.status_code == 409
    assert typo.status_code == 422  # unknown field, not silently ignored
    assert no_goldset.status_code == 404


async def test_run_show_report_and_compare(db, client):
    await _vendors(db, "tavily")
    await _gold_set(db, 77904)
    run_id = (await client.post("/runs", json=_body(77904))).json()["id"]

    show = await client.get(f"/runs/{run_id}")
    report = await client.get(f"/runs/{run_id}/report")
    compare = await client.get(f"/runs/{run_id}/compare/{run_id}")
    missing = await client.get("/runs/00000000-0000-0000-0000-000000000000")
    pairs = await client.get(f"/runs/{run_id}/vendor-comparison", params={"metric": "hit_at_1"})
    bad_metric = await client.get(f"/runs/{run_id}/vendor-comparison", params={"metric": "acc"})
    no_run = await client.get("/runs/00000000-0000-0000-0000-000000000000/vendor-comparison")

    assert show.status_code == 200 and show.json()["gold_set_version"] == 77904
    assert report.status_code == 200 and report.json()["run_id"] == run_id
    assert compare.status_code == 200 and compare.json()["identical"] == 0  # nothing scored yet
    assert compare.json()["ranking_stability"] == []
    [row, *_] = report.json()["vendors"]
    assert {"hit_at_5", "mrr", "ndcg_at_5", "p95_latency_ms", "usd_per_hit", "ci95"} <= row.keys()
    assert row["success_rate"] is None  # nothing finished: no division by zero
    assert missing.status_code == 404
    assert pairs.status_code == 200 and pairs.json() == []  # one vendor, nothing scored
    no_intent = await client.get(f"/runs/{run_id}/report", params={"intent": "x"})
    assert no_intent.status_code == 422 and "no intents" in no_intent.json()["detail"]
    assert report.json()["intents"] == []
    assert bad_metric.status_code == 422 and no_run.status_code == 404


async def test_list_runs(db, client):
    await _vendors(db, "tavily")
    await _gold_set(db, 77920)
    run_id = (await client.post("/runs", json=_body(77920))).json()["id"]

    listed = await client.get("/runs", params={"status": "pending", "mode": "live", "limit": 100})
    typo = await client.get("/runs", params={"mode": "liv"})
    too_many = await client.get("/runs", params={"limit": 101})

    row = next(r for r in listed.json() if r["id"] == run_id)
    assert (row["trials"], row["succeeded"], row["needs_replay"]) == (2, 0, False)
    assert typo.status_code == 422 and too_many.status_code == 422
