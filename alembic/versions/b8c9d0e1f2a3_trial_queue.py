"""Trials become the job queue: attempts, leases; ledger entry per attempt.

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-20

  trials.attempts / lease_owner / lease_expires_at / started_at / finished_at
  trials.error_kind             + 'internal' (our worker died or hit a bug)
  ledger_entries.attempt        UNIQUE (trial_id) → UNIQUE (trial_id, attempt)
  ix_trials_open                partial index: only pending/running trials

Runs left `running` by the old runner are CLOSED here (failed), not resumed.
Otherwise the first `searchdrift worker` would pick up a forgotten run from
weeks ago and spend credits on it. `pending` runs are left alone.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8c9d0e1f2a3"
down_revision: Union[str, Sequence[str], None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KINDS = "'timeout', 'http_error', 'parse_error', 'replay_miss'"


def _error_kind_check(kinds: str) -> None:
    op.drop_constraint("ck_trials_error_kind", "trials", type_="check")
    op.create_check_constraint("ck_trials_error_kind", "trials", f"error_kind IN ({kinds})")


def upgrade() -> None:
    # ledger_entries ------------------------------------------------------
    # Every existing call was a first attempt. Default only to fill old rows.
    op.add_column(
        "ledger_entries", sa.Column("attempt", sa.Integer(), server_default="1", nullable=False)
    )
    op.alter_column("ledger_entries", "attempt", server_default=None)
    op.drop_constraint("uq_ledger_entries_trial", "ledger_entries", type_="unique")
    op.create_unique_constraint(
        "uq_ledger_entries_trial_attempt", "ledger_entries", ["trial_id", "attempt"]
    )
    op.create_check_constraint(
        "ck_ledger_entries_attempt_positive", "ledger_entries", "attempt >= 1"
    )

    # trials --------------------------------------------------------------
    op.add_column(
        "trials", sa.Column("attempts", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column("trials", sa.Column("lease_owner", sa.Text(), nullable=True))
    for name in ("lease_expires_at", "started_at", "finished_at"):
        op.add_column("trials", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    _error_kind_check(f"{OLD_KINDS}, 'internal'")
    op.execute("UPDATE trials SET attempts = 1 WHERE status IN ('running', 'succeeded', 'failed')")

    # Close runs the old runner left behind (see the module docstring).
    op.execute(
        """
        UPDATE ledger_entries SET state = 'uncertain', resolved_at = now()
        FROM trials
        WHERE trials.id = ledger_entries.trial_id
          AND trials.status = 'running' AND ledger_entries.state = 'reserved'
        """
    )
    op.execute(
        """
        UPDATE trials SET status = 'failed', error_kind = 'internal',
               error = 'runner stopped before the queue existed', finished_at = now()
        WHERE status = 'running'
        """
    )
    op.execute(
        """
        UPDATE trials SET status = 'skipped' FROM runs
        WHERE runs.id = trials.run_id AND runs.status = 'running' AND trials.status = 'pending'
        """
    )
    op.execute(
        """
        UPDATE runs SET status = 'failed', finished_at = now(),
               error = 'runner stopped before the queue existed'
        WHERE status = 'running'
        """
    )

    op.create_check_constraint("ck_trials_attempts_non_negative", "trials", "attempts >= 0")
    op.create_check_constraint(
        "ck_trials_running_has_lease",
        "trials",
        "(status = 'running') = (lease_owner IS NOT NULL) "
        "AND (lease_owner IS NULL) = (lease_expires_at IS NULL)",
    )
    op.create_index(
        "ix_trials_open",
        "trials",
        ["run_id"],
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )


def downgrade() -> None:
    # Fails if a trial has entries for 2 attempts: the old schema can't hold
    # them, and dropping one would erase a credit from the books.
    op.drop_constraint("uq_ledger_entries_trial_attempt", "ledger_entries", type_="unique")
    op.create_unique_constraint("uq_ledger_entries_trial", "ledger_entries", ["trial_id"])
    op.drop_constraint("ck_ledger_entries_attempt_positive", "ledger_entries", type_="check")
    op.drop_column("ledger_entries", "attempt")

    op.drop_index("ix_trials_open", table_name="trials")
    op.drop_constraint("ck_trials_running_has_lease", "trials", type_="check")
    op.drop_constraint("ck_trials_attempts_non_negative", "trials", type_="check")
    op.execute("UPDATE trials SET error_kind = 'http_error' WHERE error_kind = 'internal'")
    _error_kind_check(OLD_KINDS)
    for name in ("finished_at", "started_at", "lease_expires_at", "lease_owner", "attempts"):
        op.drop_column("trials", name)
