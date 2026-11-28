"""Seed the vendor rows into the database.

Usage:
    uv run python scripts/seed_data.py

Upserts the 4 vendor rows (Tavily, Exa, Serper, Firecrawl) with budget info.
Idempotent: running it again updates existing vendors.

Gold questions are NOT seeded here any more (2026-11-28): they live in
goldsets/vN.yaml and are loaded with scripts/load_gold_set.py.
"""

import asyncio

from searchdrift.api.app import app, lifespan
from searchdrift.models import Vendor


# ---------------------------------------------------------------------------
# Vendors
# ---------------------------------------------------------------------------

VENDORS = [
    {
        "id": "tavily",
        "enabled": True,
        "budget_calls": 1000,
        "budget_period": "monthly",
    },
    {
        # $10 free credit, reset monthly; "auto" search = $7 per 1k requests
        # → ~1,428 calls/month. Our cap stays below it.
        "id": "exa",
        "enabled": True,
        "budget_calls": 1200,
        "budget_period": "monthly",
    },
    {
        "id": "serper",
        "enabled": True,
        "budget_calls": 2500,
        "budget_period": "total",
    },
    {
        # 1,000 credits/month; a search costs 2 credits (≤ 10 results),
        # so the real limit is 500 calls. Our cap stays below it.
        "id": "firecrawl",
        "enabled": True,
        "budget_calls": 400,
        "budget_period": "monthly",
    },
]

async def seed_vendors(session):
    """Insert or update vendor rows."""
    for v in VENDORS:
        existing = await session.get(Vendor, v["id"])
        if existing:
            existing.enabled = v["enabled"]
            existing.budget_calls = v["budget_calls"]
            existing.budget_period = v["budget_period"]
            print(f"  Updated vendor: {v['id']}")
        else:
            session.add(Vendor(**v))
            print(f"  Created vendor: {v['id']}")
    await session.flush()


async def main():
    async with lifespan(app):
        async with app.state.sessionmaker() as session:
            print("Seeding vendors...")
            await seed_vendors(session)

            await session.commit()
            print("\nDone! All data committed.")


if __name__ == "__main__":
    asyncio.run(main())
