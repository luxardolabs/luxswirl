"""A test stalled for half a minute on a busy machine keeps its database connection, and
one that loses it finds why in the test database's log.

The app's engine has PostgreSQL end a session that sits 30 seconds in a transaction, and
a test sits in one from its first statement to its last. Ended while the process was not
running, the next statement fails with `BrokenPipeError`, far from the cause."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def test_no_limit_ends_a_tests_own_transaction(db: AsyncSession) -> None:
    assert await db.scalar(text("SHOW idle_in_transaction_session_timeout")) == "0"
    # The limit on one statement stays the app's: a test waits no longer than a request.
    assert await db.scalar(text("SHOW statement_timeout")) == "5s"


async def test_the_log_says_when_and_why_a_connection_ended(db: AsyncSession) -> None:
    assert await db.scalar(text("SHOW log_disconnections")) == "on"
