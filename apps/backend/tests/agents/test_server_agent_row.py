"""The built-in agent row that owns what the server itself watches: one row however
often it is asked for, in no list or count of agents, and never cleaned up as stale."""

from datetime import timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import AgentNotFoundException
from app.crud.agent_crud import SERVER_AGENT_NAME, AgentCRUD
from app.models.agent_model import Agent
from app.models.enum_model import AgentApprovalStatus
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_core_service import CheckCoreService
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _real(db: AsyncSession, name: str = "attic") -> Agent:
    return await AgentCRUD.add_agent(
        db,
        Agent(
            agent_name=name,
            approval_status=AgentApprovalStatus.DISABLED,
            last_seen=utc_now(),
        ),
    )


async def test_it_is_made_once(db: AsyncSession) -> None:
    first = await AgentCRUD.get_or_create_server_agent(db)
    second = await AgentCRUD.get_or_create_server_agent(db)

    assert first == second
    row = await db.get(Agent, first)
    assert row is not None
    assert (row.is_server, row.agent_name) == (True, SERVER_AGENT_NAME)
    assert row.approval_status == AgentApprovalStatus.DISABLED
    assert row.api_key_hash is None


async def test_an_agent_that_has_its_name_keeps_it(db: AsyncSession) -> None:
    taken = await _real(db, SERVER_AGENT_NAME)

    row = await db.get(Agent, await AgentCRUD.get_or_create_server_agent(db))

    assert row is not None and row.id != taken.id
    assert row.agent_name != SERVER_AGENT_NAME
    assert not taken.is_server


async def test_no_list_or_count_of_agents_holds_it(db: AsyncSession) -> None:
    # The control: a real agent of the same status is in every one of them.
    real = await _real(db)
    await AgentCRUD.get_or_create_server_agent(db)
    since = utc_now() - timedelta(minutes=5)

    listed, total = await AgentCRUD.list_filtered_paginated(db)
    assert ([a.id for a in listed], total) == ([real.id], 1)
    assert await AgentCRUD.count_all(db) == 1
    assert await AgentCRUD.count_seen_since(db, since) == 1
    assert [a.id for a in await AgentCRUD.list_seen_since(db, since)] == [real.id]
    assert await AgentCRUD.get_active_agent_count(db) == 1
    assert [a.id for a in await AgentCRUD.get_admitted_agents(db)] == [real.id]
    assert [row[0] for row in await AgentCRUD.get_liveness_rows(db)] == [real.id]
    assert await AgentCRUD.list_active_unloaded(db) == []


async def test_the_stale_cleanup_keeps_it(db: AsyncSession) -> None:
    server = await AgentCRUD.get_or_create_server_agent(db)
    await db.execute(
        update(Agent)
        .where(Agent.id == server)
        .values(last_seen=utc_now() - timedelta(days=400))
    )

    assert await AgentCRUD.get_stale_agent_names(db, utc_now()) == []
    assert await AgentCRUD.lock_stale_agents(db, utc_now()) == []


async def test_no_one_reads_changes_or_deletes_it(db: AsyncSession) -> None:
    real = await _real(db)
    server = await AgentCRUD.get_or_create_server_agent(db)

    # The control: a real disabled agent is found, and enabled.
    assert (await AgentCoreService.get_agent_by_id(db, real.id)).id == real.id
    await AgentCoreService.enable_agent(db, real.id)

    with pytest.raises(AgentNotFoundException):
        await AgentCoreService.get_agent_by_id(db, server)
    with pytest.raises(AgentNotFoundException):
        await AgentCoreService.enable_agent(db, server)
    with pytest.raises(AgentNotFoundException):
        await AgentKeyCoreService.generate_agent_key(db, server)
    with pytest.raises(AgentNotFoundException):
        await CheckCoreService.get_admitted_agent(db, server)
    assert await AgentCoreService.get_agent_by_name(db, SERVER_AGENT_NAME) is None
