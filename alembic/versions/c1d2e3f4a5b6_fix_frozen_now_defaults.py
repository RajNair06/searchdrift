"""Fix timestamp defaults frozen at CREATE TABLE time.

Revision ID: c1d2e3f4a5b6
Revises: bc0a72fbd884
Create Date: 2026-11-27

The first migration used server_default='now()' (a string). SQLAlchemy sent
it as the quoted literal 'now()', and Postgres converted that literal ONCE,
when the table was created, into a fixed timestamp (2026-11-23 15:44:39).
Every row since then got that same value.

This migration sets the default to the function now(), which Postgres
evaluates on every INSERT. Existing rows keep their wrong timestamps (the
real times are not recorded anywhere).
"""

from typing import Sequence, Union

from alembic import op

revision: str = "c1d2e3f4a5b6"
down_revision: Union[str, Sequence[str], None] = "bc0a72fbd884"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, column) pairs whose default was frozen
COLUMNS = [
    ("gold_sets", "created_at"),
    ("vendors", "created_at"),
    ("questions", "created_at"),
    ("runs", "created_at"),
    ("cassettes", "recorded_at"),
    ("ledger_entries", "created_at"),
]


def upgrade() -> None:
    for table, column in COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT now()")


def downgrade() -> None:
    # Downgrade only restores "a default exists"; the frozen literal was a bug
    # and is not recreated.
    for table, column in COLUMNS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT now()")
