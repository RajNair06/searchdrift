"""Application settings, read from environment variables (and `.env` in development).

Only secrets and infrastructure live here (database, Redis, API keys, the
path of vendors.yaml). What each vendor costs and your budgets: vendors.yaml.
A missing or malformed value fails at startup instead of halfway through a run.
"""

from functools import lru_cache

from pydantic import PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",  # .env also holds keys we don't use yet (Gemini, Groq, ...)
        # `EXA_API_KEY=` (left blank, as .env.example ships it) means unset. Read as
        # "", it counted as a key: live calls went out with an empty key, after
        # reserving credits, instead of failing before the run.
        env_ignore_empty=True,
    )

    # Local default matches compose.yaml (host port 15432).
    database_url: str = "postgresql+asyncpg://searchdrift:searchdrift@localhost:15432/searchdrift"

    @field_validator("database_url")
    @classmethod
    def _asyncpg_url(cls, value: str) -> str:
        """Accept the URL a Postgres host hands out, written for another driver.

        SearchDrift talks to Postgres through asyncpg. A plain postgresql://
        URL makes SQLAlchemy load psycopg (not installed), and asyncpg names
        libpq's `sslmode` parameter `ssl`. Both failed with a raw traceback.
        """
        url = make_url(value)
        if url.drivername in ("postgres", "postgresql"):
            url = url.set(drivername="postgresql+asyncpg")
        query = dict(url.query)
        if "channel_binding" in query:
            # asyncpg can't do it; dropping it quietly would weaken what was asked for.
            raise ValueError("asyncpg doesn't support channel_binding: remove it from DATABASE_URL")
        if "sslmode" in query:
            query.setdefault("ssl", query.pop("sslmode"))
            url = url.set(query=query)
        return url.render_as_string(hide_password=False)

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
    ateve_api_key: SecretStr | None = None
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
            raise ValueError(f"No API key for {vendor_id}: set {vendor_id.upper()}_API_KEY in .env")
        return key.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    """Read settings once and reuse them (environment is read at first call)."""
    return Settings()
