"""questions: intent, variant_of, constraints

Three nullable columns, no default and no backfill: Postgres only changes the
catalog, and rows of frozen gold sets are not rewritten.

Revision ID: f7b8c9d0e1a2
Revises: e5a364141b24
Create Date: 2027-01-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f7b8c9d0e1a2"
down_revision: str | Sequence[str] | None = "e5a364141b24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("questions", sa.Column("intent", sa.Text(), nullable=True))
    op.add_column("questions", sa.Column("variant_of", sa.Text(), nullable=True))
    op.add_column("questions", sa.Column("constraints", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("questions", "constraints")
    op.drop_column("questions", "variant_of")
    op.drop_column("questions", "intent")
