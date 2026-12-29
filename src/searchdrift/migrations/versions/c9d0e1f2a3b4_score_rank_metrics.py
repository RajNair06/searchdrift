"""Scores: ranking quality and text-size metrics.

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-21

Nullable, with no backfill: a run keeps the grade its own code version gave it
(Score.md §6). Replaying an old run (free) gives a new run with every metric.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9d0e1f2a3b4"
down_revision: Union[str, Sequence[str], None] = "b8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHECKS = {
    "ck_scores_reciprocal_rank_range": "reciprocal_rank BETWEEN 0 AND 1",
    "ck_scores_ndcg_at_5_range": "ndcg_at_5 BETWEEN 0 AND 1",
    "ck_scores_chars_to_answer_range": "chars_to_answer BETWEEN 0 AND context_chars",
    "ck_scores_rank_metrics_together": (
        "num_nulls(reciprocal_rank, ndcg_at_5, context_chars) IN (0, 3)"
    ),
}


def upgrade() -> None:
    op.add_column("scores", sa.Column("reciprocal_rank", sa.Double(), nullable=True))
    op.add_column("scores", sa.Column("ndcg_at_5", sa.Double(), nullable=True))
    op.add_column("scores", sa.Column("context_chars", sa.Integer(), nullable=True))
    op.add_column("scores", sa.Column("chars_to_answer", sa.Integer(), nullable=True))
    for name, condition in CHECKS.items():
        op.create_check_constraint(name, "scores", condition)


def downgrade() -> None:
    for name in CHECKS:
        op.drop_constraint(name, "scores", type_="check")
    for column in ("chars_to_answer", "context_chars", "ndcg_at_5", "reciprocal_rank"):
        op.drop_column("scores", column)
