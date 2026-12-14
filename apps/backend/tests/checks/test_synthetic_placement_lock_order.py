"""The placement lock is taken before an agent's check-names hold by every
writer that takes both, so an admin's agent delete (placement lock, then the
names hold) never deadlocks with a writer of that agent's checks.

An import placing a synthetic check by selector takes the placement lock
before the names hold; a bulk create makes no synthetic check and takes the
names hold alone. Each race holds one write open (flushed, not committed)
while the agent delete starts, then commits it: the delete waits and then
deletes, never failing as a deadlock (40P01).
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.models.agent_model import Agent
from app.schemas.check_schema import BulkCheckCreateRequest, CheckUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOLD_SECONDS = 1
FINISH_SECONDS = 10
TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)


async def _agent_owning_a_placed_synthetic(worker_db) -> UUID:
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        s.add(
            make_check(
                agent_id=agent.id,
                display_name="browse",
                check_type="synthetic",
                target=TARGET,
                script_code=SCRIPT,
                assignment_mode="replicate",
                agent_selector={"tags": ["role:browser"]},
            )
        )
        await s.commit()
        return agent.id


async def _exists(worker_db, agent_id: UUID) -> bool:
    async with worker_db() as s:
        return await s.get(Agent, agent_id) is not None


async def _delete_during(worker_db, agent_id: UUID, write) -> Any:
    """Hold `write` open while an admin's delete of the agent starts, then
    commit it; the delete's outcome."""

    async def delete() -> Any:
        async with worker_db() as s:
            try:
                await AgentCoreService.delete_agent(s, agent_id, actor_is_admin=True)
                await s.commit()
            except DBAPIError as exc:
                await s.rollback()
                return f"db error {getattr(exc.orig, 'sqlstate', None)}"
            return "deleted"

    async with worker_db() as writer:
        await write(writer)
        task = asyncio.create_task(delete())
        await asyncio.sleep(HOLD_SECONDS)
        await writer.commit()
    return await asyncio.wait_for(task, FINISH_SECONDS)


async def test_an_agent_delete_waits_for_an_import_placing_a_synthetic(worker_db):
    agent_id = await _agent_owning_a_placed_synthetic(worker_db)

    async def import_(admin: AsyncSession) -> None:
        result = await CheckTransferCoreService.bulk_import_checks(
            admin,
            agent_id,
            [
                {
                    "name": "browse-2",
                    "check_type": "synthetic",
                    "target": TARGET,
                    "script_code": SCRIPT,
                    "assignment_mode": "replicate",
                    "agent_selector": {"tags": ["role:browser"]},
                }
            ],
            overwrite=False,
            actor_is_admin=True,
        )
        assert result["created"] == 1, result
        await admin.flush()

    assert await _delete_during(worker_db, agent_id, import_) == "deleted"
    assert not await _exists(worker_db, agent_id)


async def test_an_agent_delete_waits_for_a_bulk_create_of_its_checks(worker_db):
    agent_id = await _agent_owning_a_placed_synthetic(worker_db)

    async def bulk_create(admin: AsyncSession) -> None:
        result = await CheckCoreService.bulk_create_checks(
            admin, agent_id, [BulkCheckCreateRequest(url=TARGET)]
        )
        assert result.succeeded == 1, result
        await admin.flush()

    assert await _delete_during(worker_db, agent_id, bulk_create) == "deleted"
    assert not await _exists(worker_db, agent_id)


async def test_an_agent_delete_waits_for_a_clone_of_a_placed_synthetic_onto_it(
    worker_db,
):
    agent_id = await _agent_owning_a_placed_synthetic(worker_db)
    async with worker_db() as s:
        source = (await CheckCoreService.list_agent_checks(s, agent_id))[0].id

    async def clone(admin: AsyncSession) -> None:
        await CheckCoreService.clone_check(
            admin,
            source,
            agent_id,
            CheckUpdate(display_name="placed-clone"),
            actor_is_admin=True,
        )
        await admin.flush()

    assert await _delete_during(worker_db, agent_id, clone) == "deleted"
    assert not await _exists(worker_db, agent_id)
