"""The server waits for its database at startup, and readiness pings it.

app/db/db_wait.py (luxarch --emit db-wait) is the lifespan's first statement and
the /health/ready probe. Both go through the app's own session factory, so here
they reach the test's database the way the running server reaches its own.
"""

from __future__ import annotations

import pytest
from app.db.database import AsyncSessionLocal
from app.db.db_wait import DatabaseWaitError, database_ready, wait_for_database
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def test_the_startup_wait_returns_once_the_database_answers(
    db: AsyncSession,
) -> None:
    await wait_for_database(AsyncSessionLocal, deadline=10.0)


async def test_readiness_is_ready_while_the_database_answers(db: AsyncSession) -> None:
    ready = await database_ready(AsyncSessionLocal)

    assert ready.ok
    assert ready.state == "ready"


async def test_a_factory_bound_to_no_database_fails_the_start_at_once() -> None:
    """A session factory with no engine cannot be waited on: the start fails
    naming that, instead of waiting out the deadline."""
    with pytest.raises(DatabaseWaitError):
        await wait_for_database(async_sessionmaker(), deadline=10.0)


async def test_a_factory_bound_to_no_database_is_not_ready() -> None:
    ready = await database_ready(async_sessionmaker())

    assert not ready.ok
    assert ready.state == "error"
    assert ready.detail == "Database unavailable"
