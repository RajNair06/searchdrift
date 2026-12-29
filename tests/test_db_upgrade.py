"""searchdrift db upgrade: builds every table in an EMPTY database.

What an outside user runs after `pip install`: no alembic.ini, no repo.
Sync test on purpose: the migrations start their own event loop.
"""

import asyncio

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from searchdrift.config import get_settings
from searchdrift.db import upgrade_database

NAME = "searchdrift_upgrade_test"


async def _admin(admin_url: str, sql: str) -> None:
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    async with engine.connect() as db:
        await db.execute(text(sql))
    await engine.dispose()


async def _tables(url: str) -> set[str]:
    engine = create_async_engine(url)
    async with engine.connect() as db:
        rows = await db.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        tables = {r[0] for r in rows}
    await engine.dispose()
    return tables


def test_upgrade_builds_an_empty_database(monkeypatch, tmp_path):
    admin = get_settings().database_url  # the dev database: creates and drops the test one
    url = make_url(admin).set(database=NAME).render_as_string(False)
    asyncio.run(_admin(admin, f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)"))
    asyncio.run(_admin(admin, f"CREATE DATABASE {NAME}"))
    monkeypatch.chdir(tmp_path)  # not the repo: no alembic.ini to lean on
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    try:
        upgrade_database()
        upgrade_database()  # again: nothing to do, no error
        assert {"runs", "trials", "scores", "alembic_version"} <= asyncio.run(_tables(url))
    finally:
        get_settings.cache_clear()  # monkeypatch restores DATABASE_URL after the test
        asyncio.run(_admin(admin, f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)"))
