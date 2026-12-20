"""Application settings, read from environment variables (and `.env` in development).

Only secrets and infrastructure live here (database, Redis, API keys, the
path of vendors.yaml). What each vendor costs and your budgets: vendors.yaml.
A missing or malformed value fails at startup instead of halfway through a run.
"""

from functools import lru_cache

from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",  # .env also holds keys we don't use yet (Gemini, Groq, ...)
    )

    # Local default matches compose.yaml (host port 15432).
    database_url: str = "postgresql+asyncpg://searchdrift:searchdrift@localhost:15432/searchdrift"
    # Optional. Unset (or empty) = one worker, rate limited in its own memory.
    # Several workers must share their rate limits, and they do that in Redis.
    redis_url: str | None = None

    # How long a silent worker keeps its trial (trial_queue.py). Leave it: the
    # chaos test shortens it so that recovery takes seconds, not a minute.
    lease_seconds: PositiveInt = 60

    # Vendor API keys. SecretStr hides the value in logs and reprs: printing
    # settings shows '**********' instead of the key. Optional until a live
    # call actually needs one (replay mode needs no keys at all).
    tavily_api_key: SecretStr | None = None
    exa_api_key: SecretStr | None = None
    serper_api_key: SecretStr | None = None
    firecrawl_api_key: SecretStr | None = None
    mock_api_key: SecretStr | None = None  # only with MOCK_VENDOR_URL (vendors/mock.py)

    # Where your vendors, their cost and your budgets are declared
    # (env var VENDORS_FILE). Not here: cost/budget/rate are per-vendor,
    # nested and all required, which a flat list of env vars handles badly.
    vendors_file: str = "vendors.yaml"

    def has_api_key(self, vendor_id: str) -> bool:
        return getattr(self, f"{vendor_id}_api_key", None) is not None

    def api_key(self, vendor_id: str) -> str:
        """The API key for a vendor. Raises if it isn't set.

        Field name convention: `<vendor_id>_api_key` (env var `<VENDOR_ID>_API_KEY`).
        """
        key = getattr(self, f"{vendor_id}_api_key", None)
        if key is None:
            raise ValueError(
                f"No API key for {vendor_id}: set {vendor_id.upper()}_API_KEY in .env"
            )
        return key.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    """Read settings once and reuse them (environment is read at first call)."""
    return Settings()
