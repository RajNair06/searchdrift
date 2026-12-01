"""Live Tier-1 run on a frozen gold set, then replay it and check the scores match.

Usage:
    uv run python scripts/run_live.py                         # all enabled vendors
    uv run python scripts/run_live.py --vendors tavily exa    # only these
    uv run python scripts/run_live.py --replay <RUN_ID>       # no new calls: report on
                                                              # an existing live run + replay it

What it does:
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
from searchdrift.models import GoldSet, Question, Run, Vendor
from searchdrift.ratelimit import RateLimiter, bucket_shape
from searchdrift.report import compare_scores, failures, vendor_summary
from searchdrift.runner import RunConfig, create_run, execute_run, trial_counts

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


async def print_report(db, run_id: uuid.UUID) -> None:
    print(f"\nReport for run {run_id}")
    print(
        f"{'vendor':<10} {'unit':<9} {'trials':>6} {'ok':>4} {'fail':>4} {'skip':>4} "
        f"{'P':>6} {'R':>6} {'F1':>6} {'p50 ms':>7}"
    )
    fmt = lambda x: "  -" if x is None else f"{x:.3f}"  # noqa: E731
    for r in await vendor_summary(db, run_id):
        unit = r.scoring_unit or "ALL"
        latency = "-" if r.p50_latency_ms is None else f"{r.p50_latency_ms:.0f}"
        print(
            f"{r.vendor_id:<10} {unit:<9} {r.trials:>6} {r.succeeded:>4} {r.failed:>4} "
            f"{r.skipped:>4} {fmt(r.precision):>6} {fmt(r.recall):>6} {fmt(r.f1):>6} {latency:>7}"
        )
    for f in await failures(db, run_id):
        print(f"  FAILED {f.vendor_id}: {f.count} × {f.error_kind} (e.g. {f.example})")
    print("Means are over scored trials; URL questions cap precision at 1/k (Score.md §10).")


async def main(args: argparse.Namespace) -> None:
    settings = get_settings()
    async with lifespan(app):
        sessionmaker = app.state.sessionmaker
        async with sessionmaker() as db:
            if args.replay:
                live = await db.get(Run, args.replay)
                if live is None:
                    raise SystemExit(f"Run {args.replay} not found")
                config = RunConfig.model_validate(live.config)
            else:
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
                config = RunConfig(
                    mode=RunMode.LIVE, vendors=vendors, k=args.k, repeats=args.repeats
                )
                await estimate(db, gold_set, config)
                await db.rollback()  # end the read transaction before waiting for input
                # input() blocks; in a thread, the event loop stays free.
                answer = await asyncio.to_thread(input, '\nType "yes" to spend these credits: ')
                if answer.strip() != "yes":
                    print("Nothing spent.")
                    return

                live = await create_run(db, gold_set.id, config)  # budget pre-check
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

            await print_report(db, live.id)

            # Replay: same gold set, vendors, k, repeats; cassettes only.
            replay = await create_run(
                db,
                live.gold_set_id,
                RunConfig(
                    mode=RunMode.REPLAY,
                    replay_from_run_id=live.id,
                    vendors=config.vendors,
                    k=config.k,
                    repeats=config.repeats,
                ),
            )
            await db.commit()
            await execute_run(db, replay.id)
            result = await compare_scores(db, live.id, replay.id)
            print(f"\nReplay run {replay.id}: {result.identical} scores identical")
            if result.different or result.only_in_a or result.only_in_b:
                print(
                    f"  MISMATCH: {len(result.different)} different, "
                    f"{result.only_in_a} only in live, {result.only_in_b} only in replay"
                )
                for key, vendor_id, repeat in result.different[:20]:
                    print(f"    {key} / {vendor_id} / repeat {repeat}")
                raise SystemExit(1)
            print("  Replay reproduces the live run exactly. ✅")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vendors", nargs="+", help="default: every enabled vendor")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--replay", type=uuid.UUID, metavar="RUN_ID")
    asyncio.run(main(parser.parse_args()))
