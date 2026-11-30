"""Pytest fixtures shared across all tests.

The ``db`` fixture gives each test a database session whose work is always
rolled back, so tests don't leave data behind, even when the code under test
calls ``commit()`` (the runner commits once per trial).
"""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.api.app import app, lifespan


@pytest.fixture
async def db() -> AsyncIterator[AsyncSession]:
    """Provide a database session for tests.

    Lifecycle:
      1. Enter the lifespan (creates the engine and its connection pool).
      2. Borrow one connection and BEGIN an outer transaction on it.
      3. Bind a session to that connection with
         join_transaction_mode="create_savepoint": every session-level
         transaction becomes a SAVEPOINT inside the outer one. So
         ``session.commit()`` only releases a savepoint and
         ``session.rollback()`` only rolls back to it.
      4. Yield the session to the test.
      5. Roll back the outer transaction: everything the test did, committed
         or not, disappears.

    (SQLAlchemy 2.0 recipe: "Joining a Session into an External Transaction".)
    """
    async with lifespan(app):
        async with app.state.engine.connect() as conn:
            outer = await conn.begin()
            session = AsyncSession(
                bind=conn,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,  # same as the app's sessionmaker
            )
            try:
                yield session
            finally:
                await session.close()
                await outer.rollback()
