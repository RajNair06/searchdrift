"""Settings: per-vendor rate limits and budgets come from the environment,
with defaults that suit the free plans."""

import pytest
from pydantic import ValidationError

from searchdrift.config import Settings
from searchdrift.enums import BudgetPeriod

VENDOR_ENV = [
    f"{v}_{f}"
    for v in ("TAVILY", "EXA", "SERPER", "FIRECRAWL")
    for f in ("RATE_LIMIT_PER_MIN", "BUDGET_CALLS", "BUDGET_PERIOD")
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Ignore any vendor settings exported in the developer's shell."""
    for name in VENDOR_ENV:
        monkeypatch.delenv(name, raising=False)


def test_defaults_without_env():
    settings = Settings(_env_file=None)
    assert settings.vendor_settings("tavily") == {
        "rate_limit_per_min": 60,
        "budget_calls": 1000,
        "budget_period": BudgetPeriod.MONTHLY,
    }
    assert settings.vendor_settings("serper")["budget_period"] == BudgetPeriod.TOTAL
    assert settings.vendor_settings("firecrawl")["rate_limit_per_min"] == 8


def test_values_from_env_vars(monkeypatch):
    monkeypatch.setenv("TAVILY_RATE_LIMIT_PER_MIN", "90")
    monkeypatch.setenv("TAVILY_BUDGET_CALLS", "250")
    monkeypatch.setenv("TAVILY_BUDGET_PERIOD", "total")
    assert Settings(_env_file=None).vendor_settings("tavily") == {
        "rate_limit_per_min": 90,
        "budget_calls": 250,
        "budget_period": BudgetPeriod.TOTAL,
    }


def test_zero_budget_is_allowed():
    # 0 = "no live calls for this vendor", a valid choice.
    assert Settings(_env_file=None, exa_budget_calls=0).vendor_settings("exa")["budget_calls"] == 0


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("EXA_RATE_LIMIT_PER_MIN", "0"),
        ("EXA_RATE_LIMIT_PER_MIN", "-5"),
        ("EXA_RATE_LIMIT_PER_MIN", "fast"),
        ("EXA_BUDGET_CALLS", "-1"),
        ("EXA_BUDGET_CALLS", "lots"),
        ("EXA_BUDGET_PERIOD", "weekly"),
    ],
)
def test_bad_value_fails_at_startup(monkeypatch, name, bad):
    # Fails when settings load, not halfway through a live run.
    monkeypatch.setenv(name, bad)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_vendor_without_settings_gives_none():
    assert Settings(_env_file=None).vendor_settings("no-such-vendor") is None
