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


@pytest.mark.parametrize(
    ("given", "used"),
    [
        # What hosted Postgres dashboards hand out: psycopg/libpq style.
        (
            "postgresql://u:p%40ss@db.example:5432/app?sslmode=require",
            "postgresql+asyncpg://u:p%40ss@db.example:5432/app?ssl=require",
        ),
        ("postgres://u:p@db.example/app", "postgresql+asyncpg://u:p@db.example/app"),
        # Already right: kept as it is.
        (
            "postgresql+asyncpg://u:p@localhost:15432/app?ssl=disable",
            "postgresql+asyncpg://u:p@localhost:15432/app?ssl=disable",
        ),
    ],
)
def test_database_url_is_made_asyncpg(monkeypatch, given, used):
    monkeypatch.setenv("DATABASE_URL", given)
    assert Settings(_env_file=None).database_url == used


def test_database_url_channel_binding_is_refused(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example/app?channel_binding=require")
    with pytest.raises(ValueError, match="channel_binding"):
        Settings(_env_file=None)


def test_blank_api_key_is_no_key(monkeypatch):
    """.env.example ships `EXA_API_KEY=`: blank must fail before a run, not send ''."""
    monkeypatch.setenv("EXA_API_KEY", "")
    settings = Settings(_env_file=None)
    assert not settings.has_api_key("exa")
    with pytest.raises(ValueError, match="EXA_API_KEY"):
        settings.api_key("exa")
