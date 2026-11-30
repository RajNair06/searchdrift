"""Seed the four MVP vendor rows (replaces scripts/seed_data.py).

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-11-30

A vendor row exists only because its adapter exists, so rows ship as a
migration with the code: `alembic upgrade head` creates them everywhere,
including CI. A new vendor = a new migration in the same commit as its adapter.

ON CONFLICT DO NOTHING: after a row exists, the DATABASE is the source of
truth for `enabled` and `budget_calls` (changed by SQL now, PATCH later).
This migration never overwrites them. The values below are only the starting
point (budgets sit below each free tier, Vendor.md §6).
"""

from typing import Sequence, Union

from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, Sequence[str], None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO vendors (id, enabled, budget_calls, budget_period) VALUES
            ('tavily',    true, 1000, 'monthly'),  -- 1,000 credits/month
            ('exa',       true, 1200, 'monthly'),  -- $10/month ≈ 1,428 auto searches
            ('serper',    true, 2500, 'total'),    -- 2,500 one-time
            ('firecrawl', true,  400, 'monthly')   -- 1,000 credits/month, 2 per search
        ON CONFLICT (id) DO NOTHING
        """
    )


def downgrade() -> None:
    # Deliberately nothing: vendor rows are never deleted. Trials, cassettes
    # and ledger entries point at them (ON DELETE RESTRICT), Vendor.md §8.
    pass
