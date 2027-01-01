"""Pooled recall (pooled.py): the pool, labels, the metric, the CLI prompt, the API.

One URL question, gold = the asyncio docs page. Tavily returns the gold page
and a mirror; Exa returns the same mirror (written differently) and a junk
page. Whether the mirror and the junk count is up to the labels.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from searchdrift import cli
from searchdrift.api.app import app
from searchdrift.cassette import hash_request, record_cassette
from searchdrift.db import get_db
from searchdrift.enums import RunMode, TrialStatus
from searchdrift.models import GoldSet, HumanLabel, Question, Trial, Vendor
from searchdrift.pooled import build_pools, pooled_recall, pooled_text, save_label, unlabeled
from searchdrift.runner import RunConfig, create_run
from searchdrift.score_store import score_run
from searchdrift.vendors import get_adapter

GOLD = "https://docs.python.org/3/library/asyncio.html"
RESPONSES = {
    "tavily": [(GOLD, "asyncio"), ("https://mirror.example/asyncio", "Mirror")],
    # The same mirror page, written another way: one page in the pool.
    "exa": [("https://www.mirror.example/asyncio/", "Mirror"), ("https://junk.example/x", "Junk")],
}


def _body(vendor_id: str, pages: list[tuple[str, str]]) -> str:
    field = "content" if vendor_id == "tavily" else "highlights"
    text = (lambda t: t) if vendor_id == "tavily" else (lambda t: [t])
    return json.dumps(
        {"results": [{"url": u, "title": t, field: text(f"About {t}.")} for u, t in pages]}
    )


@pytest.fixture
async def run(db):
    """A finished run: one URL question + one entity question (not pooled)."""
    for vendor_id in RESPONSES:
        values = dict(
            enabled=True,
            budget_period="monthly",
            rate_limit_per_min=60,
            credits_per_call=1,
            usd_per_call="0.01",
            budget_credits=10**9,
        )
        await db.execute(
            insert(Vendor)
            .values(id=vendor_id, **values)
            .on_conflict_do_update(index_elements=[Vendor.id], set_=values)
        )
    gold_set = GoldSet(
        version=77801,
        description="pool test",
        status="frozen",
        frozen_at=datetime.now(UTC),
        content_hash="test",
    )
    db.add(gold_set)
    await db.flush()
    db.add_all(
        [
            Question(
                gold_set_id=gold_set.id,
                key="asyncio-docs",
                text="Where are the asyncio docs?",
                scoring_unit="urls",
                gold=[{"url": GOLD, "match": "exact"}],
                verification="t",
            ),
            Question(
                gold_set_id=gold_set.id,
                key="linux-creator",
                text="Who created Linux?",
                scoring_unit="entities",
                gold=[{"name": "Linus", "aliases": ["Linus"]}],
                verification="t",
            ),
        ]
    )
    await db.flush()
    run = await create_run(
        db, gold_set.id, RunConfig(mode=RunMode.LIVE, vendors=list(RESPONSES)), code_version="t"
    )
    rows = (
        await db.execute(select(Trial, Question.text).join(Question).where(Trial.run_id == run.id))
    ).all()
    for trial, text in rows:
        request = get_adapter(trial.vendor_id).build_request(query=text, k=5)
        cassette = await record_cassette(
            db=db,
            vendor_id=trial.vendor_id,
            request=request,
            request_hash=hash_request(request),
            status_code=200,
            response_body=_body(trial.vendor_id, RESPONSES[trial.vendor_id]),
            latency_ms=10,
        )
        trial.status, trial.cassette_id = TrialStatus.SUCCEEDED, cassette.id
    await db.flush()
    await score_run(db, run.id)
    return run


async def test_the_pool(db, run):
    [pool] = await build_pools(db, run.id)  # the entity question has no pool

    assert pool.key == "asyncio-docs"
    assert list(pool.pages) == [
        "mirror.example/asyncio",  # exa's trial is read first (vendors in order)
        "junk.example/x",
        "docs.python.org/3/library/asyncio.html",
    ]
    mirror = pool.pages["mirror.example/asyncio"]
    assert mirror.vendors == ["exa", "tavily"]  # written two ways, one page
    assert mirror.shown_url == "https://www.mirror.example/asyncio/"
    assert pool.pages["docs.python.org/3/library/asyncio.html"].source == "gold"
    assert [p.url for _, p in unlabeled([pool])] == ["mirror.example/asyncio", "junk.example/x"]


async def test_nothing_counts_until_the_pool_is_judged(db, run):
    report = pooled_recall(await build_pools(db, run.id))

    assert (report.questions, report.complete, report.unlabeled_pages) == (1, 0, 2)
    assert report.vendors == []
    text = pooled_text(report, run.id)
    assert f"2 pages still need a label: searchdrift label {run.id}" in text
    assert "Nothing to show yet" in text


async def test_pooled_recall_gives_credit_for_labelled_pages(db, run):
    # Written the way Exa wrote it: stored canonical, so it matches the page.
    await save_label(
        db,
        (await build_pools(db, run.id))[0].question_id,
        "https://www.mirror.example/asyncio/",
        True,
    )
    question_id = (await build_pools(db, run.id))[0].question_id
    await save_label(db, question_id, "https://junk.example/x", False)

    report = pooled_recall(await build_pools(db, run.id))

    tavily, exa = sorted(report.vendors, key=lambda v: v.vendor_id, reverse=True)
    # Relevant pages in the pool: the gold page + the mirror.
    assert (tavily.pooled_recall, tavily.gold_recall, tavily.extra_pages) == (1.0, 1.0, 1)
    # Exa missed the gold page (gold recall 0) but found the mirror: half credit.
    assert (exa.pooled_recall, exa.gold_recall, exa.extra_pages) == (0.5, 0.0, 1)
    assert (report.complete, report.unlabeled_pages) == (1, 0)
    assert "exa                1       0.000         0.500" in pooled_text(report, run.id)


async def test_a_label_can_be_corrected(db, run):
    question_id = (await build_pools(db, run.id))[0].question_id
    for relevant in (False, True):  # a mistake, then the fix
        await save_label(db, question_id, "https://junk.example/x", relevant)
    await save_label(db, question_id, "https://mirror.example/asyncio", True)

    rows = await db.scalar(
        select(func.count()).select_from(HumanLabel).where(HumanLabel.question_id == question_id)
    )
    report = pooled_recall(await build_pools(db, run.id))

    assert rows == 2  # one row per page, updated in place
    # Now 3 relevant pages; each vendor found 2 of them.
    assert {v.vendor_id: v.pooled_recall for v in report.vendors} == pytest.approx(
        {"tavily": 2 / 3, "exa": 2 / 3}
    )


async def test_save_label_refuses_what_it_cannot_judge(db, run):
    entity_q = await db.scalar(
        select(Question.id).where(
            Question.gold_set_id == run.gold_set_id, Question.key == "linux-creator"
        )
    )
    with pytest.raises(ValueError, match="only URL questions"):
        await save_label(db, entity_q, "https://x.example", True)
    with pytest.raises(LookupError):
        await save_label(db, run.id, "https://x.example", True)  # not a question id


async def test_cli_prompt_accepts_only_y_n_s_q(monkeypatch):
    answers = iter(["maybe", " Y "])
    monkeypatch.setattr(cli.typer, "prompt", lambda question: next(answers))
    monkeypatch.setattr(cli.typer, "echo", lambda *a, **k: None)
    assert await cli._ask("Right answer?") == "y"


def test_label_positions_count_per_question():
    class Q:
        def __init__(self, key):
            self.key = key

    a, b = Q("a"), Q("b")
    todo = [(a, None), (a, None), (a, None), (b, None)]
    assert cli._label_positions(todo) == [
        "question 1/2 · page 1/3",
        "question 1/2 · page 2/3",
        "question 1/2 · page 3/3",
        "question 2/2 · page 1/1",
    ]


@pytest.fixture
def label(db, run, monkeypatch, capsys):
    """Run `searchdrift label` on the test session with scripted answers.

    Returns the printed text. Fails if it asks more or fewer times than scripted.
    """

    @asynccontextmanager
    async def test_db():
        yield db

    monkeypatch.setattr(cli, "_db", test_db)

    async def go(*answers: str, **options) -> str:
        left = list(answers)

        async def ask(question: str) -> str:
            return left.pop(0)

        monkeypatch.setattr(cli, "_ask", ask)
        capsys.readouterr()
        await cli.label.__wrapped__(run.id, **options)
        assert left == []
        return capsys.readouterr().out

    return go


async def _verdicts(db) -> dict[str, bool]:
    rows = await db.execute(
        select(HumanLabel.url, HumanLabel.relevant)
        .join(Question)
        .where(Question.key == "asyncio-docs", HumanLabel.url.like("%.example/%"))
    )
    return dict(rows.all())


async def test_cli_label_asks_only_about_unlabelled_pages(db, label):
    out = await label("y", "q")
    assert "mirror.example" in out and "junk.example" in out and "now:" not in out
    assert "1 labels saved" in out

    out = await label("n")  # the mirror is not asked about again
    assert "page:  https://junk.example/x" in out and "page:  https://mirror" not in out
    assert await _verdicts(db) == {"mirror.example/asyncio": True, "junk.example/x": False}


async def test_cli_review_corrects_a_label(db, run, label):
    await label("n", "n")
    out = await label("y", "s", review=True)

    # Only the two labelled pages, with the verdict they had; never the gold page.
    assert out.count("page:") == 2 and f"page:  {GOLD}" not in out
    assert out.count("now:   wrong") == 2
    assert "1 labels changed" in out
    assert await _verdicts(db) == {"mirror.example/asyncio": True, "junk.example/x": False}
    report = pooled_recall(await build_pools(db, run.id))
    recall = {v.vendor_id: v.pooled_recall for v in report.vendors}
    assert recall == {"tavily": 1.0, "exa": 0.5}  # exa has the mirror, not the gold page


async def test_cli_review_saves_only_changes(db, label, monkeypatch):
    await label("y", "n")
    saved = []

    async def spy(db, question_id, url, relevant):
        saved.append((url, relevant))

    monkeypatch.setattr(cli, "save_label", spy)
    assert "0 labels changed" in await label("y", "s", review=True)  # same verdict, keep
    assert saved == []
    assert "1 labels changed" in await label("n", "q", review=True)  # quit keeps the first
    assert saved == [("mirror.example/asyncio", False)]


async def test_cli_review_filters_and_handles_nothing_to_review(label):
    assert "No labels to review" in await label(review=True)  # two pages are unlabelled
    await label("y", "n")
    assert "No labels to review" in await label(review=True, question="other")
    out = await label("s", "s", review=True, question="asyncio-docs")
    assert out.count("page:") == 2


@pytest.fixture
async def client(db) -> AsyncIterator[httpx.AsyncClient]:
    async def test_db():
        yield db

    app.dependency_overrides[get_db] = test_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def test_api(db, run, client):
    todo = (await client.get(f"/runs/{run.id}/pool", params={"unlabeled_only": True})).json()
    assert [p["url"] for p in todo] == ["mirror.example/asyncio", "junk.example/x"]
    for page, relevant in zip(todo, (True, False), strict=True):
        put = await client.put(
            "/labels",
            json={"question_id": page["question_id"], "url": page["url"], "relevant": relevant},
        )
        assert put.status_code == 204
    report = (await client.get(f"/runs/{run.id}/pooled-recall")).json()
    bad = await client.put("/labels", json={"question_id": str(run.id), "url": "x", "relevant": 1})

    assert report["complete"] == 1
    assert {v["vendor_id"]: v["pooled_recall"] for v in report["vendors"]} == {
        "exa": 0.5,
        "tavily": 1.0,
    }
    assert bad.status_code == 404  # not a question


async def test_a_rephrasing_has_no_pool(db, run):
    """A person would have to judge the same pages once per wording."""
    await db.execute(
        update(Question)
        .where(Question.key == "asyncio-docs", Question.gold_set_id == run.gold_set_id)
        .values(variant_of="linux-creator")
    )
    assert await build_pools(db, run.id) == []
