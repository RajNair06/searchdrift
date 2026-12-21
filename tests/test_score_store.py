"""Tests for score_trial() / score_run(): grading trials into the scores table.

Each test builds GoldSet → Question → Run → Trials (+ cassettes) inside the
savepoint from the `db` fixture, so nothing persists. The vendor is the real
"tavily" adapter, because grading parses the response with the vendor's
adapter.
"""

import json

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import IntegrityError

from searchdrift.models import Cassette, GoldSet, Question, Run, Score, Trial, Vendor
from searchdrift.score_store import score_run, score_trial

GOLD = [{"name": "Guido van Rossum", "aliases": ["Guido van Rossum", "Guido"]}]

# Rank 1 mentions the gold entity, rank 2 doesn't → P 0.5, R 1.0, F1 0.667.
TAVILY_BODY = {
    "results": [
        {"url": "https://a.example/python", "title": "Python history",
         "content": "Python was created by Guido van Rossum in 1991."},
        {"url": "https://b.example/snakes", "title": "Snakes",
         "content": "Pythons are large snakes."},
    ]
}


async def _make_run(db, version):
    """GoldSet → Question → Run, plus the tavily vendor row if missing."""
    if await db.get(Vendor, "tavily") is None:
        db.add(
            Vendor(id="tavily", credits_per_call=1, budget_credits=1000, budget_period="monthly")
        )
    gold_set = GoldSet(version=version, description="score test", status="draft")
    db.add(gold_set)
    await db.flush()
    question = Question(
        gold_set_id=gold_set.id, key="python-creator", text="Who created Python?",
        scoring_unit="entities", gold=GOLD, verification="test",
    )
    run = Run(gold_set_id=gold_set.id, config={"k": 5, "repeats": 3}, code_version="test")
    db.add_all([question, run])
    await db.flush()
    return run, question


async def _add_trial(db, run, question, repeat, status="succeeded", body=TAVILY_BODY):
    """One trial; succeeded trials get a cassette, failed ones an error_kind."""
    cassette_id = None
    if status == "succeeded":
        cassette = Cassette(
            vendor_id="tavily", request_hash=f"v1|test{repeat}", request={},
            status_code=200, response_body=json.dumps(body), latency_ms=100,
        )
        db.add(cassette)
        await db.flush()
        cassette_id = cassette.id
    trial = Trial(
        run_id=run.id, question_id=question.id, vendor_id="tavily",
        repeat_index=repeat, status=status, cassette_id=cassette_id,
        error_kind="timeout" if status == "failed" else None,
    )
    db.add(trial)
    await db.flush()
    return trial


async def _score_count(db, run):
    stmt = select(func.count()).select_from(Score).join(Trial).where(Trial.run_id == run.id)
    return await db.scalar(stmt)


# ---------------------------------------------------------------------------
# score_trial
# ---------------------------------------------------------------------------


async def test_score_trial_writes_row(db):
    run, question = await _make_run(db, 88801)
    trial = await _add_trial(db, run, question, 1)

    grade = await score_trial(db, trial.id)

    row = await db.scalar(select(Score).where(Score.trial_id == trial.id))
    assert row.precision == 0.5 and row.recall == 1.0
    assert row.f1 == pytest.approx(2 / 3)
    assert row.matched == {"gold": [0], "ranks": [1]}
    assert (row.reciprocal_rank, row.ndcg_at_5) == (1.0, 1.0)
    first, second = (len(x["title"] + x["content"]) for x in TAVILY_BODY["results"])
    assert (row.chars_to_answer, row.context_chars) == (first, first + second)
    assert grade.f1 == row.f1


async def test_score_trial_twice_keeps_one_row(db):
    """Idempotent: a re-score updates the row, no duplicate, no error."""
    run, question = await _make_run(db, 88802)
    trial = await _add_trial(db, run, question, 1)

    await score_trial(db, trial.id)
    # As if graded before the rank metrics existed: a re-score must fill them.
    old = {"reciprocal_rank": None, "ndcg_at_5": None, "context_chars": None}
    await db.execute(
        update(Score).where(Score.trial_id == trial.id).values(chars_to_answer=None, **old)
    )
    await score_trial(db, trial.id)

    assert await _score_count(db, run) == 1
    row = await db.scalar(
        select(Score).where(Score.trial_id == trial.id).execution_options(populate_existing=True)
    )
    assert row.reciprocal_rank == 1.0 and row.chars_to_answer is not None


async def test_score_trial_rejects_failed_trial(db):
    """A failed trial has no answer: grading it is a bug, not a zero."""
    run, question = await _make_run(db, 88803)
    trial = await _add_trial(db, run, question, 1, status="failed")

    with pytest.raises(ValueError, match="not succeeded"):
        await score_trial(db, trial.id)
    assert await _score_count(db, run) == 0


async def test_score_trial_zero_results_scores_zero(db):
    """0 results is a real answer ("nothing found"): it scores 0, not no-score."""
    run, question = await _make_run(db, 88804)
    trial = await _add_trial(db, run, question, 1, body={"results": []})

    grade = await score_trial(db, trial.id)

    assert (grade.precision, grade.recall, grade.f1) == (0.0, 0.0, 0.0)


# ---------------------------------------------------------------------------
# score_run
# ---------------------------------------------------------------------------


async def test_score_run_scores_only_succeeded(db):
    run, question = await _make_run(db, 88805)
    await _add_trial(db, run, question, 1)
    await _add_trial(db, run, question, 2)
    failed = await _add_trial(db, run, question, 3, status="failed")

    scored = await score_run(db, run.id)

    assert scored == 2
    assert await _score_count(db, run) == 2
    assert await db.scalar(select(Score).where(Score.trial_id == failed.id)) is None


async def test_score_run_uses_two_statements(db):
    """No N+1: 1 SELECT + 1 INSERT, whatever the number of trials."""
    run, question = await _make_run(db, 88806)
    for repeat in (1, 2, 3):
        await _add_trial(db, run, question, repeat)

    statements = []
    sync_engine = db.bind.sync_engine

    def count(conn, cursor, statement, *args):
        statements.append(statement.split()[0])

    event.listen(sync_engine, "before_cursor_execute", count)
    try:
        await score_run(db, run.id)
    finally:
        event.remove(sync_engine, "before_cursor_execute", count)

    assert statements == ["SELECT", "INSERT"]


async def test_score_run_empty_run(db):
    run, _ = await _make_run(db, 88807)
    assert await score_run(db, run.id) == 0


# ---------------------------------------------------------------------------
# Table constraints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"reciprocal_rank": 1.5, "ndcg_at_5": 1.0, "context_chars": 10},
        {"reciprocal_rank": 1.0, "ndcg_at_5": 1.5, "context_chars": 10},
        {"reciprocal_rank": 1.0, "ndcg_at_5": 1.0, "context_chars": 10, "chars_to_answer": 11},
        {"reciprocal_rank": 1.0},  # half-graded: all of these metrics or none
    ],
)
async def test_bad_rank_metrics_rejected(db, bad):
    run, question = await _make_run(db, 88809)
    trial = await _add_trial(db, run, question, 1)

    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(Score(trial_id=trial.id, precision=1.0, recall=1.0, f1=1.0,
                         matched={"gold": [], "ranks": []}, **bad))
            await db.flush()


async def test_score_out_of_range_rejected(db):
    """CHECK 0–1: the database refuses an impossible grade from a buggy scorer."""
    run, question = await _make_run(db, 88808)
    trial = await _add_trial(db, run, question, 1)

    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(Score(trial_id=trial.id, precision=1.5, recall=1.0, f1=1.0,
                         matched={"gold": [], "ranks": []}))
            await db.flush()
