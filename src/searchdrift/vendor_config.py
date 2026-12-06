"""vendors.yaml: which vendors you benchmark, what they cost, your budgets.

Two halves, like gold.py + gold_store.py:
- load_vendor_file(): pure. Reads and validates the YAML. Every field is
  required, so a vendor without a cost fails HERE, before any DB write.
- sync_vendors(): makes the vendor rows match the file (the file is the
  desired state; the rows are the copy every worker reads under the ledger lock).
"""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.enums import BudgetPeriod
from searchdrift.models import Vendor
from searchdrift.vendors import get_adapter


class _Strict(BaseModel):
    # extra="forbid": a typo'd key ("credit_per_call") is an error, not silently ignored.
    model_config = ConfigDict(extra="forbid", frozen=True)


class VendorCost(_Strict):
    credits_per_call: PositiveInt
    # Decimal, not float: money. 0 is allowed (a self-hosted or free vendor).
    usd_per_call: Decimal = Field(ge=0, max_digits=10, decimal_places=6)


class VendorBudget(_Strict):
    credits: int = Field(ge=0)  # 0 = "no live calls"
    period: BudgetPeriod


class VendorSpec(_Strict):
    """One vendor entry. No field has a default: all are compulsory."""

    id: str
    cost: VendorCost
    budget: VendorBudget
    rate_limit_per_min: PositiveInt

    @field_validator("id")
    @classmethod
    def _has_adapter(cls, vendor_id: str) -> str:
        # A row without code to call it would only fail later, mid-run.
        try:
            get_adapter(vendor_id)
        except KeyError as exc:
            raise ValueError(f"no adapter for vendor {vendor_id!r}") from exc
        return vendor_id


class VendorsFile(_Strict):
    vendors: list[VendorSpec] = Field(min_length=1)

    @field_validator("vendors")
    @classmethod
    def _unique_ids(cls, vendors: list[VendorSpec]) -> list[VendorSpec]:
        ids = [v.id for v in vendors]
        if len(set(ids)) != len(ids):
            raise ValueError(f"vendor ids must be unique: {ids}")
        return vendors


def load_vendor_file(path: str | Path) -> VendorsFile:
    """Read and validate vendors.yaml. Raises FileNotFoundError or ValidationError."""
    with open(path) as f:
        return VendorsFile.model_validate(yaml.safe_load(f))


@dataclass(frozen=True)
class SyncResult:
    created: list[str]
    updated: list[str]  # existing rows whose values changed
    disabled: list[str]  # rows not in the file


async def sync_vendors(db: AsyncSession, file: VendorsFile) -> SyncResult:
    """Make the vendor rows match the file. The caller commits.

    Listed vendors: created or updated, and enabled. Unlisted vendors:
    disabled, never deleted (trials, cassettes and ledger entries point at them).
    """
    # FOR UPDATE: a concurrent sync, or a reserve_credit reading the budget,
    # waits for this transaction instead of reading half-updated rows.
    rows = {v.id: v for v in await db.scalars(select(Vendor).with_for_update())}
    created, updated = [], []
    for spec in file.vendors:
        values = {
            "enabled": True,
            "credits_per_call": spec.cost.credits_per_call,
            "usd_per_call": spec.cost.usd_per_call,
            "budget_credits": spec.budget.credits,
            "budget_period": spec.budget.period,
            "rate_limit_per_min": spec.rate_limit_per_min,
        }
        row = rows.get(spec.id)
        if row is None:
            db.add(Vendor(id=spec.id, **values))
            created.append(spec.id)
            continue
        if any(getattr(row, column) != value for column, value in values.items()):
            updated.append(spec.id)
        for column, value in values.items():
            setattr(row, column, value)

    listed = {spec.id for spec in file.vendors}
    disabled = []
    for vendor_id, row in rows.items():
        if vendor_id not in listed and row.enabled:
            row.enabled = False
            disabled.append(vendor_id)
    await db.flush()
    return SyncResult(created, updated, disabled)
