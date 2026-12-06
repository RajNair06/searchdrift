"""Vendor cost + budget in credits, ledger counts credits, run idempotency key.

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-06

Why: the ledger counted CALLS, but Firecrawl charges 2 credits per search;
its real cost was hidden in a halved budget (400 "calls"). Now:
  vendors.credits_per_call      what one call costs, in the vendor's unit
  vendors.usd_per_call          list price, for cross-vendor comparison
  vendors.budget_calls  →  budget_credits (same unit as credits_per_call)
  ledger_entries.credits        credits reserved by that entry (a snapshot)
  runs.idempotency_key          UNIQUE, for POST /runs

Backfill: credits_per_call = 2 for firecrawl (its known price), 1 otherwise;
budget_credits = old budget_calls × credits_per_call (same real cap);
each old ledger entry = its vendor's credits_per_call. usd_per_call stays
NULL until `searchdrift vendors sync` writes it from vendors.yaml; a live
run refuses a vendor without it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, Sequence[str], None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # vendors -------------------------------------------------------------
    # A CHECK follows a renamed column automatically in Postgres.
    op.alter_column("vendors", "budget_calls", new_column_name="budget_credits")
    # server_default only to fill existing rows; dropped right after, so a
    # new row must say its cost (no silent default of 1).
    op.add_column(
        "vendors",
        sa.Column("credits_per_call", sa.Integer(), server_default="1", nullable=False),
    )
    op.execute("UPDATE vendors SET credits_per_call = 2 WHERE id = 'firecrawl'")
    op.execute("UPDATE vendors SET budget_credits = budget_credits * credits_per_call")
    op.alter_column("vendors", "credits_per_call", server_default=None)
    op.create_check_constraint(
        "ck_vendors_credits_per_call_positive", "vendors", "credits_per_call > 0"
    )
    op.add_column("vendors", sa.Column("usd_per_call", sa.Numeric(10, 6), nullable=True))
    op.create_check_constraint(
        "ck_vendors_usd_per_call_non_negative", "vendors", "usd_per_call >= 0"
    )

    # ledger_entries ------------------------------------------------------
    op.add_column(
        "ledger_entries",
        sa.Column("credits", sa.Integer(), server_default="1", nullable=False),
    )
    op.execute(
        """
        UPDATE ledger_entries SET credits = vendors.credits_per_call
        FROM vendors WHERE vendors.id = ledger_entries.vendor_id
        """
    )
    op.alter_column("ledger_entries", "credits", server_default=None)
    op.create_check_constraint(
        "ck_ledger_entries_credits_positive", "ledger_entries", "credits > 0"
    )

    # runs ----------------------------------------------------------------
    op.add_column("runs", sa.Column("idempotency_key", sa.Text(), nullable=True))
    # UNIQUE allows many NULLs: runs created without a key (CLI) don't collide.
    op.create_unique_constraint("uq_runs_idempotency_key", "runs", ["idempotency_key"])


def downgrade() -> None:
    op.drop_constraint("uq_runs_idempotency_key", "runs", type_="unique")
    op.drop_column("runs", "idempotency_key")
    op.drop_constraint("ck_ledger_entries_credits_positive", "ledger_entries", type_="check")
    op.drop_column("ledger_entries", "credits")
    op.drop_constraint("ck_vendors_usd_per_call_non_negative", "vendors", type_="check")
    op.drop_column("vendors", "usd_per_call")
    op.execute("UPDATE vendors SET budget_credits = budget_credits / credits_per_call")
    op.drop_constraint("ck_vendors_credits_per_call_positive", "vendors", type_="check")
    op.drop_column("vendors", "credits_per_call")
    op.alter_column("vendors", "budget_credits", new_column_name="budget_calls")
