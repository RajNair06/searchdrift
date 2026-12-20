"""Chaos test: kill workers at random, then check that nothing was lost or doubled.

    docker compose up -d
    uv run python chaos/chaos.py            # about 1-2 minutes, spends nothing

1. Create a database of its own, a fake vendor, and one live run.
2. Start real `searchdrift worker` processes.
3. SIGKILL the one that is in the middle of a trial; start a new one. Repeat.
4. SIGTERM them all: each must finish its trial and leave no lease behind.
5. Start new workers, let them finish the run, and check the books.

Spends nothing and touches nothing real: the workers get no API keys, don't
see .env, and only know the database `searchdrift_chaos`.
"""

import argparse
import asyncio
import os
import random
import signal
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
ROOT = Path(__file__).parent.parent

from mock_vendor import MockVendor  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine  # noqa: E402

DB_NAME = "searchdrift_chaos"
VENDORS_YAML = """
vendors:
  - id: mock
    cost: {credits_per_call: 1, usd_per_call: 0}
    budget: {credits: 100000, period: total}
    rate_limit_per_min: 6000
"""


class Workers:
    """The worker processes, and what they left in the database."""

    def __init__(self, env: dict, log_dir: Path, engine: AsyncEngine):
        self.env, self.log_dir, self.engine = env, log_dir, engine
        self.alive: dict[int, asyncio.subprocess.Process] = {}
        self.started = 0

    async def start(self) -> None:
        self.started += 1
        with open(self.log_dir / f"worker-{self.started}.log", "w") as log:  # noqa: ASYNC230
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "searchdrift.cli", "worker",
                env=self.env, cwd=self.log_dir, stdout=log, stderr=log,
            )  # fmt: skip
        self.alive[process.pid] = process

    async def busy(self) -> list[int]:
        """Pids of our living workers that hold a trial right now."""
        async with self.engine.connect() as db:
            owners = await db.scalars(
                text("SELECT lease_owner FROM trials WHERE status = 'running'")
            )
            pids = {int(owner.split(":")[1]) for owner in owners}  # host:pid:random
        return [pid for pid in self.alive if pid in pids]

    async def wait_busy(self, count: int) -> list[int]:
        deadline = time.monotonic() + 45
        while len(pids := await self.busy()) < count:
            if time.monotonic() > deadline:
                raise SystemExit("Workers found no trials: raise --repeats or lower --kills")
            await asyncio.sleep(0.05)
        return pids

    async def end(self, pid: int, sig: signal.Signals) -> int:
        process = self.alive.pop(pid)
        process.send_signal(sig)
        return await asyncio.wait_for(process.wait(), 30)


async def create_database(admin_url, url: str) -> None:
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    async with engine.connect() as db:
        await db.execute(text(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)"))
        await db.execute(text(f"CREATE DATABASE {DB_NAME}"))
    await engine.dispose()
    migrate = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "alembic", "upgrade", "head",
        cwd=ROOT, env={**os.environ, "DATABASE_URL": url},
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    if await migrate.wait():
        raise SystemExit("Migration failed")


async def check(engine: AsyncEngine, vendor: MockVendor, kills: int) -> list[str]:
    """Compare the database with what the fake vendor saw. Returns what is wrong."""
    async with engine.connect() as db:

        async def one(sql: str) -> int:
            return await db.scalar(text(sql)) or 0

        total = await one("SELECT count(*) FROM trials")
        final = await one("SELECT count(*) FROM trials WHERE status IN ('succeeded', 'failed')")
        succeeded = await one("SELECT count(*) FROM trials WHERE status = 'succeeded'")
        gave_up = await one("SELECT count(*) FROM trials WHERE error_kind = 'internal'")
        scored = await one(
            "SELECT count(DISTINCT trial_id) FROM scores JOIN trials t ON t.id = trial_id "
            "WHERE t.status = 'succeeded'"
        )
        scores = await one("SELECT count(*) FROM scores")
        attempts = await one("SELECT sum(attempts) FROM trials")
        retried = await one("SELECT count(*) FROM trials WHERE attempts > 1")
        entries = await one("SELECT count(*) FROM ledger_entries")
        reserved = await one("SELECT count(*) FROM ledger_entries WHERE state = 'reserved'")
        counted = await one("SELECT sum(credits) FROM ledger_entries WHERE state <> 'released'")
        run_status = await db.scalar(text("SELECT status FROM runs"))

    print(f"\ntrials     {total}: {succeeded} succeeded, {total - succeeded} failed "
          f"({gave_up} gave up after 3 dead workers), {retried} needed a retry")
    print(f"vendor     {vendor.calls.total()} calls received {dict(vendor.calls)}, "
          f"{vendor.billed} billed")
    print(f"our books  {entries} reservations, {counted} credits counted\n")  # fmt: skip
    checks = {
        "the run is completed": run_status == "completed",
        "every trial has exactly one final result": final == total,
        "every succeeded trial has exactly one score": scores == scored == succeeded,
        "every attempt has exactly one reservation": entries == attempts,
        "no reservation is left open": reserved == 0,
        "no call happened without a reservation": vendor.calls.total() <= entries,
        "every billed call is counted": vendor.billed <= counted,
        # At most one call is in doubt per kill: not a book full of "maybe".
        "credits counted but not billed ≤ kills": counted - vendor.billed <= kills,
        "the chaos was real (killed trials were retried)": retried > 0,
    }
    for name, ok in checks.items():
        print(f"  {'ok  ' if ok else 'FAIL'}  {name}")
    return [name for name, ok in checks.items() if not ok]


async def main(args: argparse.Namespace) -> int:
    rng = random.Random(args.seed)
    vendor = MockVendor(args.seed)
    server = await vendor.start()
    port = server.sockets[0].getsockname()[1]
    # Before searchdrift is imported: the mock adapter registers itself on import.
    os.environ["MOCK_VENDOR_URL"] = f"http://127.0.0.1:{port}/search"

    from searchdrift import pipeline
    from searchdrift.config import get_settings
    from searchdrift.db import open_database

    settings = get_settings()
    admin_url = make_url(settings.database_url)
    url = admin_url.set(database=DB_NAME).render_as_string(hide_password=False)
    await create_database(admin_url, url)
    engine = create_async_engine(url)

    with tempfile.TemporaryDirectory() as tmp:
        log_dir = Path(tmp)
        (log_dir / "vendors.yaml").write_text(VENDORS_YAML)
        async with open_database(url) as sessions, sessions() as db:
            await pipeline.sync_vendor_file(db, log_dir / "vendors.yaml")
            await pipeline.load_gold_set(db, ROOT / args.goldset, freeze=True)
            await pipeline.create_live_run(db, pipeline.RunRequest(repeats=args.repeats))
            await db.commit()

        # A complete list, not a copy of os.environ: no API key can slip in.
        env = {
            "PATH": os.environ["PATH"],
            "DATABASE_URL": url,
            "REDIS_URL": settings.redis_url or "redis://localhost:16379/0",
            "MOCK_VENDOR_URL": os.environ["MOCK_VENDOR_URL"],
            "MOCK_API_KEY": "not-a-secret",
            "LEASE_SECONDS": "10",
        }
        workers = Workers(env, log_dir, engine)
        failed: list[str] = []
        try:
            for _ in range(args.workers):
                await workers.start()

            for n in range(1, args.kills + 1):
                await asyncio.sleep(rng.uniform(0.3, 1.5))
                pid = rng.choice(await workers.wait_busy(1))
                await workers.end(pid, signal.SIGKILL)
                print(f"kill {n}/{args.kills}: worker {pid}", flush=True)
                await workers.start()

            pids = await workers.wait_busy(args.workers)
            codes = await asyncio.gather(*(workers.end(pid, signal.SIGTERM) for pid in pids))
            async with engine.connect() as db:
                left = await db.scalars(
                    text("SELECT lease_owner FROM trials WHERE status = 'running'")
                )
                abandoned = [o for o in left if int(o.split(":")[1]) in pids]
            print(f"SIGTERM to {len(pids)} busy workers: exit codes {codes}, "
                  f"{len(abandoned)} leases left behind", flush=True)  # fmt: skip
            if any(codes) or abandoned:
                failed.append("SIGTERM is a clean stop")

            for _ in range(args.workers):
                await workers.start()
            deadline = time.monotonic() + 120
            while True:
                async with engine.connect() as db:
                    status = await db.scalar(text("SELECT status FROM runs"))
                if status not in ("pending", "running") or time.monotonic() > deadline:
                    break
                await asyncio.sleep(0.5)
            failed += await check(engine, vendor, args.kills)
        finally:
            for pid in list(workers.alive):
                await workers.end(pid, signal.SIGKILL)
            if failed or sys.exc_info()[0]:
                for log in sorted(log_dir.glob("*.log")):  # noqa: ASYNC240
                    print(f"--- {log.name}\n{log.read_text()[-1500:]}")
            await engine.dispose()
            server.close()
    if not args.keep:
        admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as db:
            await db.execute(text(f"DROP DATABASE {DB_NAME} WITH (FORCE)"))
        await admin.dispose()
    print(f"\n{'FAILED: ' + '; '.join(failed) if failed else 'PASSED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--kills", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=3, help="trials = questions × repeats")
    parser.add_argument("--goldset", default="goldsets/v1.yaml")
    parser.add_argument("--seed", type=int, help="repeat the same random choices")
    parser.add_argument("--keep", action="store_true", help=f"keep the database {DB_NAME}")
    sys.exit(asyncio.run(main(parser.parse_args())))
