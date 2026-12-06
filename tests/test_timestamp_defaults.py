"""Timestamp defaults must be the function now(), not a frozen value.

Regression test for a real bug (2026-11-27): server_default="now()" (a
string) became a fixed timestamp at CREATE TABLE time, so every row got the
same created_at. That silently broke the monthly budget check in the ledger
(entries made in December would be dated November and never counted).
"""

from sqlalchemy import text

COLUMNS = [
    ("gold_sets", "created_at"),
    ("vendors", "created_at"),
    ("questions", "created_at"),
    ("runs", "created_at"),
    ("cassettes", "recorded_at"),
    ("ledger_entries", "created_at"),
]


async def test_timestamp_defaults_call_now(db):
    """Each timestamp column's default is the now() function, not a literal."""
    for table, column in COLUMNS:
        result = await db.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        )
        default = result.scalar_one()
        assert default == "now()", f"{table}.{column} default is {default!r}, expected now()"


async def test_new_row_gets_current_time(db):
    """A new vendor row is stamped with the current transaction time."""
    await db.execute(
        text(
            "INSERT INTO vendors (id, credits_per_call, budget_credits, budget_period) "
            "VALUES ('ts-default-test', 1, 1, 'total')"
        )
    )
    result = await db.execute(
        text("SELECT created_at = now() FROM vendors WHERE id = 'ts-default-test'")
    )
    # now() is fixed for the whole transaction, so equality is exact.
    assert result.scalar_one() is True
