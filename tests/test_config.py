"""Settings: only secrets and infrastructure come from the environment.
Vendor cost, budgets and rate limits live in vendors.yaml (test_vendor_config.py)."""

import pytest

from searchdrift.config import Settings


def test_vendors_file_default_and_override(monkeypatch):
    monkeypatch.delenv("VENDORS_FILE", raising=False)
    assert Settings(_env_file=None).vendors_file == "vendors.yaml"
    monkeypatch.setenv("VENDORS_FILE", "/etc/searchdrift/vendors.yaml")
    assert Settings(_env_file=None).vendors_file == "/etc/searchdrift/vendors.yaml"


def test_vendor_budget_env_vars_are_no_longer_read(monkeypatch):
    """The old <VENDOR>_BUDGET_CALLS etc. are ignored, not half-supported."""
    monkeypatch.setenv("TAVILY_BUDGET_CALLS", "5")
    assert not hasattr(Settings(_env_file=None), "tavily_budget_calls")


def test_api_key_missing_names_the_env_var(monkeypatch):
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    with pytest.raises(ValueError, match="EXA_API_KEY"):
        Settings(_env_file=None).api_key("exa")


def test_api_key_is_read_and_hidden(monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "secret-123")
    settings = Settings(_env_file=None)
    assert settings.api_key("exa") == "secret-123"
    assert "secret-123" not in repr(settings)  # SecretStr: never printed
