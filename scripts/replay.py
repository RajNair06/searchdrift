"""Replay a run from its recordings and report on it. Zero network, zero credits.

Usage:
    uv run python scripts/replay.py RUN_ID                 # replay RUN_ID, report, compare
    uv run python scripts/replay.py RUN_ID --report-only   # just the report of RUN_ID

RUN_ID can be a live run or a replay run (a replay's trials point at the same
recorded responses). The script:
    1. creates a new replay run with RUN_ID's gold set, vendors, k and repeats,
       and executes it from the cassettes (scored with the CURRENT code);
    2. prints the new run's per-vendor report;
    3. compares every trial's score with RUN_ID's.

Identical scores = the code still grades these responses the same way.
Differences are expected only after a parser or scorer change (a re-grade);
the script then exits with code 1 so a check in a script or CI notices.
"""

import argparse
import asyncio
import uuid

from searchdrift.api.app import app, lifespan
from searchdrift.models import Run
from searchdrift.report import compare_scores, comparison_text, report_text
from searchdrift.runner import RunError, replay_run


async def main(run_id: uuid.UUID, report_only: bool) -> int:
    async with lifespan(app):
        async with app.state.sessionmaker() as db:
            source = await db.get(Run, run_id)
            if source is None:
                raise SystemExit(f"Run {run_id} not found")
            if report_only:
                print(await report_text(db, run_id))
                return 0

            try:
                replay = await replay_run(db, run_id)
            except RunError as exc:
                raise SystemExit(f"Can't replay: {exc}") from exc
            print(f"Replay run {replay.id} of {run_id} ({replay.status})\n")
            print(await report_text(db, replay.id))
            result = await compare_scores(db, run_id, replay.id)
            print("\nCompared with the source run: " + comparison_text(result, "source", "replay"))
            return 1 if (result.different or result.only_in_a or result.only_in_b) else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_id", type=uuid.UUID, metavar="RUN_ID")
    parser.add_argument("--report-only", action="store_true", help="don't create a replay")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.run_id, args.report_only)))
