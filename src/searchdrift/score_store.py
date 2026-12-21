"""Grade succeeded trials and store the grades in the scores table.

This is the I/O shell around the pure scorer in scoring.py:
  load (1 SELECT) → parse + score in Python → save (1 INSERT … ON CONFLICT).

Rules: docs/entities/Score.md.
- Only succeeded trials get a Score (a failed trial has no answer to grade).
- Writing a Score is idempotent: scoring a trial again updates its one row.
- The caller owns the transaction: these functions never commit.
"""

import json
import uuid
from collections.abc import Sequence

from sqlalchemy import Row, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.enums import TrialStatus
from searchdrift.models import Cassette, Question, Score, Trial
from searchdrift.scoring import ScoreResult, score_results
from searchdrift.vendors import get_adapter


async def score_trial(db: AsyncSession, trial_id: uuid.UUID) -> ScoreResult:
    """Grade one succeeded trial and upsert its Score row.

    The runner calls this right after a trial succeeds (Score.md §6).

    Raises:
        ValueError: the trial does not exist or did not succeed. Scoring a
            failed trial is a caller bug: a zero would hide an outage.
    """
    rows = await _load_succeeded(db, Trial.id == trial_id)
    if not rows:
        raise ValueError(f"Trial {trial_id} not found or not succeeded")
    grade = _grade(rows[0])
    await _upsert(db, [_score_values(rows[0].id, grade)])
    return grade


async def score_run(db: AsyncSession, run_id: uuid.UUID) -> int:
    """Grade every succeeded trial of a run. Returns how many were scored.

    Failed, skipped and pending trials are left without a Score.
    Always 2 SQL statements, whatever the number of trials (no N+1).
    """
    rows = await _load_succeeded(db, Trial.run_id == run_id)
    values = [_score_values(row.id, _grade(row)) for row in rows]
    await _upsert(db, values)
    return len(values)


async def _load_succeeded(db: AsyncSession, condition) -> Sequence[Row]:
    """Load everything needed to grade the matching trials, in ONE query.

    The JOINs bring each trial's question (gold) and cassette (response) in
    the same round trip. Loading trials first and then each question and
    cassette one by one would be 1 + 2N queries (the N+1 problem).
    """
    stmt = (
        select(
            Trial.id,
            Trial.vendor_id,
            Question.scoring_unit,
            Question.gold,
            Cassette.response_body,
        )
        .join(Question, Question.id == Trial.question_id)
        .join(Cassette, Cassette.id == Trial.cassette_id)
        .where(condition, Trial.status == TrialStatus.SUCCEEDED)
    )
    result = await db.execute(stmt)
    return result.all()


def _grade(row: Row) -> ScoreResult:
    """Parse the recorded response with the vendor's adapter, then score it."""
    results = get_adapter(row.vendor_id).parse_response(json.loads(row.response_body))
    return score_results(results, row.scoring_unit, row.gold)


def _score_values(trial_id: uuid.UUID, grade: ScoreResult) -> dict:
    """One scores-table row as a dict, for a multi-row INSERT."""
    return {
        "id": uuid.uuid4(),
        "trial_id": trial_id,
        "precision": grade.precision,
        "recall": grade.recall,
        "f1": grade.f1,
        "reciprocal_rank": grade.reciprocal_rank,
        "ndcg_at_5": grade.ndcg_at_5,
        "context_chars": grade.context_chars,
        "chars_to_answer": grade.chars_to_answer,
        "matched": {"gold": list(grade.matched_gold), "ranks": list(grade.relevant_ranks)},
    }


async def _upsert(db: AsyncSession, values: list[dict]) -> None:
    """Insert all rows in one statement; a trial already scored is updated.

    ON CONFLICT (trial_id) makes a re-score (e.g. a crashed worker's trial
    picked up again in week 3) update the one row instead of failing on the
    UNIQUE constraint or creating a second Score.
    """
    if not values:
        return  # INSERT with zero rows is invalid SQL
    stmt = insert(Score).values(values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[Score.trial_id],
        # Every graded column, so a new metric can't be forgotten here.
        set_={col: stmt.excluded[col] for col in values[0] if col not in ("id", "trial_id")},
    )
    await db.execute(stmt)
