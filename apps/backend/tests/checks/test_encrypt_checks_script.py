"""`python -m app.scripts.migrate_encrypt_checks` works on the database the server
is configured with."""

from __future__ import annotations

import pytest
from app.scripts.migrate_encrypt_checks import migrate_checks
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


async def test_a_plaintext_target_in_the_configured_database_is_encrypted(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    async with worker_db() as db:
        agent = make_agent()
        db.add(agent)
        await db.flush()
        check = make_check(agent_id=agent.id)
        db.add(check)
        await db.flush()
        await db.execute(text("UPDATE checks SET target = 'https://plain.test'"))
        await db.commit()

    await migrate_checks()

    async with worker_db() as db:
        stored = await db.scalar(text("SELECT target FROM checks"))
        assert stored is not None and stored.startswith("gAAAA")
        await db.refresh(check := await db.merge(check))
        assert check.target == "https://plain.test"
