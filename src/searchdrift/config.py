"""Application settings, read from environment variables (and `.env` in development).

One place for every setting means nothing is hard-coded, and a missing or
malformed value fails at startup instead of halfway through a run.
"""

from functools import lru_cache

from pydantic import NonNegativeInt, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from searchdrift.enums import BudgetPeriod


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",  # .env also holds keys we don't use yet (Gemini, Groq, ...)
    )

    # Local default matches compose.yaml (host port 15432).
    database_url: str = "postgresql+asyncpg://searchdrift:searchdrift@localhost:15432/searchdrift"
    # Local default matches compose.yaml (host port 16379).
    redis_url: str = "redis://localhost:16379/0"

    # Vendor API keys. SecretStr hides the value in logs and reprs: printing
    # settings shows '**********' instead of the key. Optional until a live
    # call actually needs one (replay mode needs no keys at all).
    tavily_api_key: SecretStr | None = None
    exa_api_key: SecretStr | None = None
    serper_api_key: SecretStr | None = None
    firecrawl_api_key: SecretStr | None = None

    # Live calls per minute, per vendor (env var `<VENDOR_ID>_RATE_LIMIT_PER_MIN`).
    # Defaults sit below each vendor's free-plan limit (checked 2026-11-30),
    # leaving room for the limiter's burst: worst minute = rate + rate // 10.
    # On a paid plan, raise yours; keep rate + rate // 10 <= your plan's limit.
    # PositiveInt: 0 or a negative value fails at startup.
    tavily_rate_limit_per_min: PositiveInt = 60  # Tavily: 100/min
    exa_rate_limit_per_min: PositiveInt = 300  # Exa: 10/s
    serper_rate_limit_per_min: PositiveInt = 120  # Serper: not published; cautious
    firecrawl_rate_limit_per_min: PositiveInt = 8  # Firecrawl free plan: 10/min

    # Our own cap on live calls per budget period (env vars
    # `<VENDOR_ID>_BUDGET_CALLS`, `<VENDOR_ID>_BUDGET_PERIOD`). The ledger
    # refuses a call once the cap is reached. It only counts calls SearchDrift
    # makes: if you use the same key elsewhere, set the cap lower.
    # Period: "monthly" (credits refresh each month) or "total" (one-time grant).
    # NonNegativeInt: 0 is allowed and means "no live calls".
    tavily_budget_calls: NonNegativeInt = 1000  # free: 1,000 credits/month
    tavily_budget_period: BudgetPeriod = BudgetPeriod.MONTHLY
    exa_budget_calls: NonNegativeInt = 1200  # free: $10/month ≈ 1,428 searches
    exa_budget_period: BudgetPeriod = BudgetPeriod.MONTHLY
    serper_budget_calls: NonNegativeInt = 2500  # free: 2,500 credits, one-time
    serper_budget_period: BudgetPeriod = BudgetPeriod.TOTAL
    firecrawl_budget_calls: NonNegativeInt = 400  # free: 1,000 credits/month, 2 per search
    firecrawl_budget_period: BudgetPeriod = BudgetPeriod.MONTHLY

    def vendor_settings(self, vendor_id: str) -> dict[str, object] | None:
        """The operator's settings for a vendor, as vendor-row column values.

        None if this vendor has no settings here (then its row is left alone).
        """
        fields = ("rate_limit_per_min", "budget_calls", "budget_period")
        if not all(hasattr(self, f"{vendor_id}_{f}") for f in fields):
            return None
        return {f: getattr(self, f"{vendor_id}_{f}") for f in fields}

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
