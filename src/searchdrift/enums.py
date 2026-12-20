"""Fixed value sets for the text columns that only allow a few values.

One StrEnum per column. Each member IS a str (`TrialStatus.FAILED == "failed"`),
so the database column stays TEXT and existing rows need no change. What we
gain: a typo (`TrialStatus.FIALED`) is an AttributeError your editor and ruff
can see, instead of a CHECK violation in the middle of a run.

The database CHECK constraints in models.py are built from these enums, so
the two can't list different values. Adding a member still needs an Alembic
migration that replaces the CHECK (autogenerate does not detect CHECK changes);
tests/test_enums.py fails until that migration runs.

Member order matters only for readability of the generated CHECK text.
This module imports nothing from SQLAlchemy so pure code (gold.py, scoring.py)
can use it.
"""

from enum import StrEnum


class RunMode(StrEnum):
    """Run.config["mode"]. Lives in JSONB (validated by RunConfig), so no CHECK."""

    LIVE = "live"  # call the vendor, record a new cassette (chunk 8)
    REPLAY = "replay"  # reproduce a source run's cassettes; never the network


class GoldSetStatus(StrEnum):
    DRAFT = "draft"  # editable
    FROZEN = "frozen"  # never changes again


class BudgetPeriod(StrEnum):
    MONTHLY = "monthly"  # budget resets on the 1st (UTC)
    TOTAL = "total"  # one-time budget, never resets


class ScoringUnit(StrEnum):
    ENTITIES = "entities"
    URLS = "urls"


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TrialStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"  # e.g. budget exceeded; no call was made


class ErrorKind(StrEnum):
    """Why a trial failed. Vendor's fault vs ours: docs/entities/Trial.md §6."""

    TIMEOUT = "timeout"  # vendor
    HTTP_ERROR = "http_error"  # vendor (mostly)
    PARSE_ERROR = "parse_error"  # us, or a vendor API change
    REPLAY_MISS = "replay_miss"  # us
    INTERNAL = "internal"  # us: the worker died MAX_ATTEMPTS times, or hit a bug


class LedgerState(StrEnum):
    RESERVED = "reserved"  # before the call
    SETTLED = "settled"  # call completed (success or failure)
    RELEASED = "released"  # call never made
    UNCERTAIN = "uncertain"  # timed out; counted as spent (safe direction)
