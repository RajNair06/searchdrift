"""Fixed-value columns are guarded twice: in Python (StrEnum) and in Postgres (CHECK).

1. Drift guard: each enum lists exactly the values the live DB CHECK allows.
   Add an enum member without a migration → this test fails.
2. Python layer: the ORM rejects an unknown value before any SQL is sent.
3. Reading a row gives back the enum member, not a bare str.
4. Database layer: raw SQL (no ORM) still can't store an unknown value.
"""

import re
import uuid
from enum import StrEnum

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.enums import (
    BudgetPeriod,
    ErrorKind,
    GoldSetStatus,
    LedgerState,
    RunStatus,
    ScoringUnit,
    TrialStatus,
)
from searchdrift.models import GoldSet

# (CHECK constraint name, enum it must match)
CHECKS = [
    ("ck_gold_sets_status", GoldSetStatus),
    ("ck_vendors_budget_period", BudgetPeriod),
    ("ck_questions_scoring_unit", ScoringUnit),
    ("ck_runs_status", RunStatus),
    ("ck_trials_status", TrialStatus),
    ("ck_trials_error_kind", ErrorKind),
    ("ck_ledger_entries_state", LedgerState),
]


@pytest.mark.parametrize(("constraint", "enum_cls"), CHECKS, ids=[c for c, _ in CHECKS])
async def test_enum_matches_db_check(db: AsyncSession, constraint: str, enum_cls: type[StrEnum]):
    """The values allowed by the live database equal the enum's values."""
    definition = (
        await db.execute(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name"),
            {"name": constraint},
        )
    ).scalar_one_or_none()
    assert definition is not None, f"{constraint} missing: run `alembic upgrade head`"

    # Postgres rewrites IN (...) as = ANY (ARRAY['a'::text, 'b'::text])
    db_values = set(re.findall(r"'([^']+)'::text", definition))
    assert db_values == {m.value for m in enum_cls}


async def test_orm_rejects_unknown_value_before_sql(db: AsyncSession):
    """A typo'd string fails in Python (ValueError), never reaching Postgres."""
    db.add(GoldSet(id=uuid.uuid4(), version=99999, description="t", status="drafft"))
    with pytest.raises(StatementError) as exc_info:
        await db.flush()
    assert isinstance(exc_info.value.orig, ValueError)
    assert not isinstance(exc_info.value, IntegrityError)  # not a DB error


async def test_orm_reads_back_enum_member(db: AsyncSession):
    gs = GoldSet(id=uuid.uuid4(), version=99999, description="t")
    db.add(gs)
    await db.flush()
    db.expunge_all()  # force a real SELECT, not the cached object

    status = (await db.execute(select(GoldSet.status).where(GoldSet.id == gs.id))).scalar_one()
    assert status is GoldSetStatus.DRAFT  # server_default, read back as the member
    assert status == "draft"  # and still equal to the plain string


async def test_db_rejects_unknown_gold_set_status(db: AsyncSession):
    """The new CHECK (migration d4e5f6a7b8c9) guards writes that skip the ORM."""
    with pytest.raises(IntegrityError, match="ck_gold_sets_status"):
        await db.execute(
            text(
                "INSERT INTO gold_sets (id, version, description, status) "
                "VALUES (gen_random_uuid(), 99999, 't', 'drafft')"
            )
        )
