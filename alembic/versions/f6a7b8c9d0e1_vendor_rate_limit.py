"""Add vendors.rate_limit_per_min (Vendor.md §5: week 2, Redis rate limiter).

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-11-30

Starting values sit below each vendor's documented limit (checked 2026-11-30):
  tavily     100/min (dev key, per account)        → 60
  exa        10/s on /search                        → 300
  serper     not published for free credits         → 120 (conservative)
  firecrawl  10/min on /search (free plan)          → 8
Like enabled/budget, the database owns these values after this migration.
The server default (60) only covers rows created without a value.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "vendors",
        sa.Column("rate_limit_per_min", sa.Integer(), server_default="60", nullable=False),
    )
    op.create_check_constraint(
        "ck_vendors_rate_limit_positive", "vendors", "rate_limit_per_min > 0"
    )
    op.execute(
        """
        UPDATE vendors SET rate_limit_per_min = v.rate
        FROM (VALUES ('tavily', 60), ('exa', 300), ('serper', 120), ('firecrawl', 8))
             AS v(id, rate)
        WHERE vendors.id = v.id
        """
    )


def downgrade() -> None:
    op.drop_constraint("ck_vendors_rate_limit_positive", "vendors", type_="check")
    op.drop_column("vendors", "rate_limit_per_min")
