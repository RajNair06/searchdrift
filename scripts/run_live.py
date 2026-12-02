"""Live Tier-1 run on a frozen gold set, then replay it and check the scores match.

Usage:
    uv run python scripts/run_live.py                         # all enabled vendors
    uv run python scripts/run_live.py --vendors tavily exa    # only these

Replaying or re-reporting an existing run (no credits): scripts/replay.py.

What it does:
    0. Copies your vendor settings from .env (<VENDOR>_RATE_LIMIT_PER_MIN,
       <VENDOR>_BUDGET_CALLS, <VENDOR>_BUDGET_PERIOD, or the defaults in
       config.py) into the vendor rows.
    1. Prints a cost estimate per vendor (calls, credits, budget left, time)
       and waits for you to type "yes". Nothing is spent before that.
    2. Creates the live run and executes it through the normal runner: credit
       ledger, kill switch, Redis rate limiter, cassettes, scoring.
    3. Prints the per-vendor report (P/R/F1 by scoring unit, failures).
    4. Creates a REPLAY of the live run (cassettes only, zero network) and
       checks that every trial gets exactly the same score.

⚠️  Steps 1-2 spend real credits. Commit first: the run records the git SHA,
    and uncommitted code is stored as "<sha>-dirty".
"""

import argparse
import asyncio
import math
import time
import uuid

from redis.asyncio import Redis
from sqlalchemy import func, select

from searchdrift.api.app import app, lifespan
from searchdrift.client import open_vendor_clients
from searchdrift.config import get_settings
from searchdrift.enums import GoldSetStatus, RunMode
from searchdrift.ledger import credits_used
from searchdrift.models import GoldSet, Question, Vendor
from searchdrift.ratelimit import RateLimiter, bucket_shape
from searchdrift.report import compare_scores, comparison_text, report_text
from searchdrift.runner import (
    RunConfig,
    apply_vendor_settings,
    create_run,
    execute_run,
    replay_run,
    trial_counts,
)

# What one call costs in the vendor's own units (checked 2026-11-27, Vendor.md).
VENDOR_COST = {
    "tavily": "1 credit",
    "exa": "$0.007",
    "serper": "1 credit",
    "firecrawl": "2 credits",
}


async def estimate(db, gold_set: GoldSet, config: RunConfig) -> None:
    n_questions = await db.scalar(
        select(func.count()).select_from(Question).where(Question.gold_set_id == gold_set.id)
    )
    calls = n_questions * config.repeats
    print(
        f"\nGoldSet v{gold_set.version} (frozen): "
        f"{n_questions} questions × {config.repeats} repeat(s)"
    )
    print(
        f"{'vendor':<10} {'calls':>6} {'cost per call':>14} {'budget left':>12} {'min. time':>10}"
    )
    slowest = 0.0
    for vendor_id in config.vendors:
        vendor = await db.get(Vendor, vendor_id)
        left = vendor.budget_calls - await credits_used(db, vendor)
        capacity, _ = bucket_shape(vendor.rate_limit_per_min)
        minutes = max(0, calls - capacity) / vendor.rate_limit_per_min
        slowest = max(slowest, minutes)
        print(
            f"{vendor_id:<10} {calls:>6} {VENDOR_COST.get(vendor_id, '?'):>14} "
            f"{left:>12} {math.ceil(minutes):>8} m"
        )
    # Trials run one after another, so a slow vendor's waits pace the whole run.
    print(f"\nExpect ≥ {math.ceil(slowest)} min (rate limits) plus network time.")


async def show_progress(sessionmaker, run_id: uuid.UUID, total: int) -> None:
    """Print trial counts every 15 s, on its OWN session (the runner's is busy)."""
    start = time.monotonic()
    while True:
        await asyncio.sleep(15)
        async with sessionmaker() as db:
            counts = await trial_counts(db, run_id)
        done = total - counts.get("pending", 0) - counts.get("running", 0)
        print(f"  [{time.monotonic() - start:5.0f}s] {done}/{total} trials done {dict(counts)}")


async def main(args: argparse.Namespace) -> None:
    settings = get_settings()
    async with lifespan(app):
        sessionmaker = app.state.sessionmaker
        async with sessionmaker() as db:
            gold_set = await db.scalar(
                select(GoldSet)
                .where(GoldSet.status == GoldSetStatus.FROZEN)
                .order_by(GoldSet.version.desc())
                .limit(1)
            )
            if gold_set is None:
                raise SystemExit("No frozen gold set (scripts/load_gold_set.py --freeze)")
            vendors = args.vendors or list(
                await db.scalars(select(Vendor.id).where(Vendor.enabled).order_by(Vendor.id))
            )
            config = RunConfig(mode=RunMode.LIVE, vendors=vendors, k=args.k, repeats=args.repeats)
            # .env → vendor rows, so the estimate and the run use your limits + budgets.
            await apply_vendor_settings(db, settings)
            await db.commit()
            await estimate(db, gold_set, config)
            # Keep the plain id: rollback() expires every loaded object, and
            # reading gold_set.id afterwards would trigger a lazy load, which
            # async SQLAlchemy can't do implicitly (MissingGreenlet).
            gold_set_id = gold_set.id
            await db.rollback()  # end the read transaction before waiting for input
            # input() blocks; in a thread, the event loop stays free.
            answer = await asyncio.to_thread(input, '\nType "yes" to spend these credits: ')
            if answer.strip() != "yes":
                print("Nothing spent.")
                return

            live = await create_run(db, gold_set_id, config)  # budget pre-check
            await db.commit()
            total = sum((await trial_counts(db, live.id)).values())
            print(f"Live run {live.id} ({live.code_version}): {total} trials")

            redis = Redis.from_url(settings.redis_url)
            progress = asyncio.create_task(show_progress(sessionmaker, live.id, total))
            try:
                async with open_vendor_clients(config.vendors, settings) as clients:
                    counts = await execute_run(
                        db, live.id, clients=clients, limiter=RateLimiter(redis)
                    )
            finally:
                progress.cancel()
                await redis.aclose()
            print(f"Live run finished: {dict(counts)}")

            print("\n" + await report_text(db, live.id))
            # Replay it right away: proves the recordings reproduce the scores.
            replay = await replay_run(db, live.id)
            result = await compare_scores(db, live.id, replay.id)
            print(f"\nReplay run {replay.id}: " + comparison_text(result, "live", "replay"))
            if result.different or result.only_in_a or result.only_in_b:
                raise SystemExit(1)
            print("Replay reproduces the live run exactly. ✅")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vendors", nargs="+", help="default: every enabled vendor")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--k", type=int, default=5)
    asyncio.run(main(parser.parse_args()))
