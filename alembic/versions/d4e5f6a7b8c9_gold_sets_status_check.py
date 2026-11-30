"""Add CHECK (status IN ('draft', 'frozen')) to gold_sets.

Revision ID: d4e5f6a7b8c9
Revises: 32f963f23503
Create Date: 2026-11-30

The first migration tied 'frozen' to frozen_at/content_hash but never limited
status to the two allowed values, so a typo like 'drafft' was accepted (and,
because code checks == 'frozen', a typo'd set counted as editable).
Written by hand: autogenerate does not detect CHECK constraints.
Safe on existing data: the only real row (v1) is 'frozen'.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, Sequence[str], None] = "32f963f23503"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_gold_sets_status", "gold_sets", "status IN ('draft', 'frozen')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_gold_sets_status", "gold_sets", type_="check")
