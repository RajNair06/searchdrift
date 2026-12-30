"""vendors.yaml: every field is required, validated before any DB write,
and `sync_vendors` makes the vendor rows match the file."""

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select

from searchdrift.models import Vendor
from searchdrift.vendor_config import VendorsFile, load_vendor_file, sync_vendors

REPO_FILE = Path(__file__).parent.parent / "vendors.yaml"


def _entry(**override) -> dict:
    entry = {
        "id": "tavily",
        "cost": {"credits_per_call": 1, "usd_per_call": 0.008},
        "budget": {"credits": 1000, "period": "monthly"},
        "rate_limit_per_min": 60,
    }
    entry.update(override)
    return entry


def _without(key: str) -> dict:
    entry = _entry()
    del entry[key]
    return entry


# ---------------------------------------------------------------------------
# Loading (pure, no DB)
# ---------------------------------------------------------------------------


def test_repo_vendors_file_is_valid():
    file = load_vendor_file(REPO_FILE)
    by_id = {v.id: v for v in file.vendors}
    assert set(by_id) == {"tavily", "exa", "serper", "firecrawl", "ateve"}
    assert by_id["firecrawl"].cost.credits_per_call == 2  # the cost that used to be hidden


def test_yaml_number_becomes_exact_decimal(tmp_path):
    path = tmp_path / "vendors.yaml"
    path.write_text(yaml.safe_dump({"vendors": [_entry()]}))
    assert load_vendor_file(path).vendors[0].cost.usd_per_call == Decimal("0.008")


@pytest.mark.parametrize(
    "entry",
    [
        _without("cost"),  # cost is compulsory
        _without("budget"),
        _without("rate_limit_per_min"),
        _entry(cost={"credits_per_call": 1}),  # usd_per_call missing
        _entry(cost={"usd_per_call": 0.01}),  # credits_per_call missing
        _entry(cost={"credits_per_call": 0, "usd_per_call": 0.01}),
        _entry(cost={"credits_per_call": 1, "usd_per_call": -0.01}),
        _entry(cost={"credit_per_call": 1, "usd_per_call": 0.01}),  # typo'd key
        _entry(budget={"credits": -1, "period": "monthly"}),
        _entry(budget={"credits": 10, "period": "weekly"}),
        _entry(rate_limit_per_min=0),
        _entry(id="nosuchvendor"),  # no adapter to call it with
        _entry(extra_field=True),
    ],
)
def test_invalid_entry_is_rejected(entry):
    with pytest.raises(ValidationError):
        VendorsFile.model_validate({"vendors": [entry]})


def test_duplicate_ids_and_empty_list_are_rejected():
    with pytest.raises(ValidationError, match="unique"):
        VendorsFile.model_validate({"vendors": [_entry(), _entry()]})
    with pytest.raises(ValidationError):
        VendorsFile.model_validate({"vendors": []})


def test_missing_file_fails(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_vendor_file(tmp_path / "nope.yaml")


# ---------------------------------------------------------------------------
# Sync (DB)
# ---------------------------------------------------------------------------


async def _rows(db) -> dict[str, Vendor]:
    query = select(Vendor).execution_options(populate_existing=True)
    return {v.id: v for v in await db.scalars(query)}


async def test_sync_writes_the_file_into_the_rows(db):
    file = VendorsFile.model_validate(
        {
            "vendors": [
                _entry(rate_limit_per_min=7),
                _entry(
                    id="firecrawl",
                    cost={"credits_per_call": 2, "usd_per_call": "0.0107"},
                    budget={"credits": 800, "period": "monthly"},
                ),
            ]
        }
    )

    result = await sync_vendors(db, file)

    rows = await _rows(db)
    assert (rows["tavily"].rate_limit_per_min, rows["tavily"].usd_per_call) == (7, Decimal("0.008"))
    fc = rows["firecrawl"]
    assert (fc.credits_per_call, fc.budget_credits, fc.enabled) == (2, 800, True)
    # exa and serper aren't in this file: disabled, not deleted.
    assert rows["exa"].enabled is False and rows["serper"].enabled is False
    assert set(result.disabled) >= {"exa", "serper"}


async def test_sync_twice_changes_nothing_the_second_time(db):
    file = load_vendor_file(REPO_FILE)
    await sync_vendors(db, file)

    again = await sync_vendors(db, file)

    assert (again.created, again.updated, again.disabled) == ([], [], [])


async def test_sync_reenables_a_killed_vendor(db):
    """The file is the desired state: the kill switch lasts until the next sync."""
    file = load_vendor_file(REPO_FILE)
    await sync_vendors(db, file)
    (await db.get(Vendor, "tavily")).enabled = False
    await db.flush()

    result = await sync_vendors(db, file)

    assert result.updated == ["tavily"]
    assert (await _rows(db))["tavily"].enabled is True
