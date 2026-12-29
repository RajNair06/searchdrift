"""Database engine (connection pool), session factory, and FastAPI dependency.

The engine is created once per process and shared. It keeps a pool of open
Postgres connections, because opening a new one costs a TCP handshake plus
authentication on every request.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Parent class for every ORM model.

    Inheriting from this tells SQLAlchemy "this class maps to a database table."
    Alembic reads ``Base.metadata`` to know which tables exist, so it can
    generate migrations that create or alter them.
    """


# Inside the package, so an installed SearchDrift (no git clone) can create its
# tables too. alembic.ini at the repo root points here for `alembic` commands.
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def upgrade_database() -> None:
    """Create or update every table in DATABASE_URL. Safe to run again.

    Synchronous on purpose: the migration environment (migrations/env.py)
    starts its own event loop with asyncio.run().
    """
    from alembic import command
    from alembic.config import Config

    config = Config()  # no alembic.ini needed: only where the scripts are
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    command.upgrade(config, "head")


def make_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(
        database_url,
        pool_size=5,  # connections kept open
        max_overflow=5,  # extra connections allowed under bursts
        pool_pre_ping=True,  # test a pooled connection before use; drops dead ones
    )


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker:
    # expire_on_commit=False: objects stay readable after commit without
    # another round trip to the database (important in async code).
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def open_database(database_url: str) -> AsyncIterator[async_sessionmaker]:
    """Engine + session factory for one process that isn't the API (the CLI).

    The API builds the same pair in its lifespan; the CLI used to borrow that
    lifespan, which tied a command-line tool to the web app's startup code.
    The pool is closed on exit, even after an error.
    """
    engine = make_engine(database_url)
    try:
        yield make_sessionmaker(engine)
    finally:
        await engine.dispose()


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: gives each endpoint a database session.

    Lifecycle per request:
      1. Create a session from the pool (one connection borrowed).
      2. Endpoint runs (db.add, db.execute, etc.).
      3. On success: commit the transaction.
      4. On exception: rollback, then re-raise so FastAPI returns 500.
      5. Always: close the session (return the connection to the pool).

    The endpoint never writes ``async with`` — FastAPI runs this generator
    around the endpoint automatically.
    """
    sessionmaker = request.app.state.sessionmaker
    async with sessionmaker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# Type alias so endpoints stay short:  async def my_endpoint(db: DB):
DB = Annotated[AsyncSession, Depends(get_db)]
