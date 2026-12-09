"""The agent's row a placement judgement holds (`hold_agent_for_placement`)
conflicts with every other writer of the agent's name or tags: an admin's
edit, a raw UPDATE, a FOR SHARE or FOR NO KEY UPDATE reader, and a pending
agent's heartbeat.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.schemas.agent_schema import AgentUpdate
from app.services.core.agent_core_service import AgentCoreService
from fixtures.factories import make_agent
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.integration


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def test_the_placement_hold_holds_up_an_admins_retag(worker_db):
    agent_id = await _agent(worker_db, tags=["role:db"])
    async with worker_db() as editor:
        assert await CheckCRUD.hold_placement(editor)
        assert await CheckCRUD.hold_agent_for_placement(editor, agent_id)

        async def admin_retag() -> None:
            async with worker_db() as admin:
                await AgentCoreService.update_agent(
                    admin,
                    agent_id,
                    AgentUpdate(tags=["role:browser"]),
                    actor_is_admin=True,
                )
                await admin.commit()

        task = asyncio.create_task(admin_retag())
        await asyncio.sleep(1)
        assert not task.done(), "the admin's tag write did not wait"
        await editor.commit()
    await asyncio.wait_for(task, 10)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE agents SET tags = '[\"role:browser\"]' WHERE id = :id",
        "UPDATE agents SET agent_name = 'renamed-raw' WHERE id = :id",
        "SELECT 1 FROM agents WHERE id = :id FOR SHARE",
        "SELECT 1 FROM agents WHERE id = :id FOR NO KEY UPDATE",
    ],
)
async def test_the_placement_hold_conflicts(worker_db, statement):
    agent_id = await _agent(worker_db, tags=["role:db"])
    async with worker_db() as editor:
        assert await CheckCRUD.hold_agent_for_placement(editor, agent_id)
        async with worker_db() as other:
            await other.execute(text("SET LOCAL lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError):
                await other.execute(text(statement), {"id": agent_id})
            await other.rollback()
        await editor.rollback()


async def test_a_pending_heartbeat_waits_for_the_placement_hold(worker_db):
    """The heartbeat's tag write (pending only) holds `lock_without_key` first."""
    agent_id = await _agent(worker_db, approval_status="pending", tags=["a"])
    async with worker_db() as editor:
        assert await CheckCRUD.hold_agent_for_placement(editor, agent_id)
        async with worker_db() as hb:
            await hb.execute(text("SET LOCAL lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError):
                await AgentCRUD.lock_without_key(hb, agent_id)
            await hb.rollback()
        await editor.rollback()
