"""Load a gold-set YAML file into the database, and optionally freeze it.

Usage:
    uv run python scripts/load_gold_set.py goldsets/v1.yaml            # sync (draft)
    uv run python scripts/load_gold_set.py goldsets/v1.yaml --freeze   # sync + freeze

Sync makes the draft GoldSet match the file exactly (upsert by key, delete
missing keys). --freeze then validates, hashes and freezes it, in the same
transaction. Freezing is one-way: corrections after it need a new version.
"""

import argparse
import asyncio

from searchdrift.api.app import app, lifespan
from searchdrift.gold import load_gold_file
from searchdrift.gold_store import freeze_gold_set, sync_gold_set


async def main(path: str, freeze: bool) -> None:
    gold_file = load_gold_file(path)  # fails here, before any DB write, if invalid
    async with lifespan(app):
        async with app.state.sessionmaker() as db:
            gold_set = await sync_gold_set(db, gold_file)
            print(f"Synced GoldSet v{gold_set.version}: {len(gold_file.questions)} questions")
            if freeze:
                await freeze_gold_set(db, gold_file.version)
                print(f"Frozen at {gold_set.frozen_at:%Y-%m-%d %H:%M:%S %Z}")
                print(f"content_hash = {gold_set.content_hash}")
            await db.commit()  # one transaction: sync and freeze land together or not at all


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path")
    parser.add_argument("--freeze", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.path, args.freeze))
