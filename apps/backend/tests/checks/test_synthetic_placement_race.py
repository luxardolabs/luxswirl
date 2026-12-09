"""An editor's agent rename, retag or approval is judged on the synthetic
checks placed by selector as committed, with no admin write placing one in
flight.

A replicate or distribute synthetic check reaches every agent its selector
matches, whichever agent owns it, so the owner's synthetic guard does not
cover an agent it reaches. An admin's creation of such a check, or a change of
its selector, holds the placement lock to its transaction's end; an editor's
agent change that could move a synthetic check takes it before judging, so it
waits for the admin's write and judges what it committed (refused), or is
answered busy when the wait runs past its share of the statement timeout.

Each race holds the admin's write open (flushed, not committed) while the
editor's change starts, then commits it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import AuthorizationException, CheckBusyException
from app.models.agent_model import Agent
from app.schemas.agent_schema import AgentUpdate
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# How long the admin's write is held open after the editor's change starts.
HOLD_SECONDS = 1
# Past the request's wait for the lock (60% of the 5 s statement timeout).
LONG_HOLD_SECONDS = 4
# How long the editor's change is given once the admin's write commits.
FINISH_SECONDS = 10

TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)
NEW_NAME = "browser-host"
TAG = "role:browser"


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _stored_agent(worker_db, agent_id: UUID) -> Agent:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        s.expunge(agent)
        return agent


async def _reaching(worker_db, agent_id: UUID) -> set[UUID]:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return await AgentAssignmentCoreService.synthetic_checks_reaching(s, agent)


def _create_replicated(owner_id: UUID, selector: dict[str, Any]):
    async def create(admin: AsyncSession) -> None:
        await CheckCoreService.create_check(
            admin,
            owner_id,
            CheckCreate(
                display_name="browse",
                check_type="synthetic",
                target=TARGET,
                script_code=SCRIPT,
                assignment_mode="replicate",
                agent_selector=selector,
            ),
            actor_is_admin=True,
        )
        await admin.flush()

    return create


async def _race(
    worker_db,
    admin_write: Callable[[AsyncSession], Awaitable[None]],
    editor_change: Callable[[AsyncSession], Awaitable[Any]],
    *,
    hold: float = HOLD_SECONDS,
) -> Any:
    """Hold `admin_write` open while `editor_change` starts, then commit it.

    Returns what the editor's change returned and committed, "refused" when it
    raised AuthorizationException, or "busy" for CheckBusyException (both
    rolled back)."""

    async def editor() -> Any:
        async with worker_db() as s:
            try:
                outcome = await editor_change(s)
            except AuthorizationException:
                await s.rollback()
                return "refused"
            except CheckBusyException:
                await s.rollback()
                return "busy"
            await s.commit()
            return outcome

    async with worker_db() as admin:
        await admin_write(admin)
        task = asyncio.create_task(editor())
        await asyncio.sleep(hold)
        await admin.commit()
    return await asyncio.wait_for(task, FINISH_SECONDS)


def _update(agent_id: UUID, data: AgentUpdate, *, actor_is_admin: bool = False):
    async def change(s: AsyncSession) -> str:
        await AgentCoreService.update_agent(
            s, agent_id, data, actor_is_admin=actor_is_admin
        )
        await s.flush()
        return "changed"

    return change


async def test_an_editors_rename_waits_for_a_replicated_synthetic_being_created(
    worker_db,
):
    owner = await _agent(worker_db)
    renamed = await _agent(worker_db, agent_name="plain-host")

    outcome = await _race(
        worker_db,
        _create_replicated(owner, {"agent_ids": [NEW_NAME]}),
        _update(renamed, AgentUpdate(agent_name=NEW_NAME)),
    )

    assert outcome in ("refused", "busy")
    assert (await _stored_agent(worker_db, renamed)).agent_name == "plain-host"
    assert await _reaching(worker_db, renamed) == set()


async def test_an_editors_retag_waits_for_a_selector_moving_onto_the_tag(worker_db):
    owner = await _agent(worker_db)
    retagged = await _agent(worker_db, tags=["role:db"])
    async with worker_db() as s:
        check = make_check(
            agent_id=owner,
            display_name="browse",
            check_type="synthetic",
            target=TARGET,
            script_code=SCRIPT,
            assignment_mode="replicate",
            agent_selector={"tags": ["role:elsewhere"]},
        )
        s.add(check)
        await s.commit()
        check_id = check.id

    async def reselect(admin: AsyncSession) -> None:
        await CheckCoreService.update_check(
            admin,
            check_id,
            CheckUpdate(agent_selector={"tags": [TAG]}),
            actor_is_admin=True,
        )
        await admin.flush()

    outcome = await _race(
        worker_db, reselect, _update(retagged, AgentUpdate(tags=[TAG]))
    )

    assert outcome in ("refused", "busy")
    assert (await _stored_agent(worker_db, retagged)).tags == ["role:db"]
    assert await _reaching(worker_db, retagged) == set()


async def test_an_editors_rename_waits_for_an_import_placing_a_synthetic(worker_db):
    owner = await _agent(worker_db)
    renamed = await _agent(worker_db, agent_name="plain-host")

    async def import_(admin: AsyncSession) -> None:
        result = await CheckTransferCoreService.bulk_import_checks(
            admin,
            owner,
            [
                {
                    "name": "browse",
                    "check_type": "synthetic",
                    "target": TARGET,
                    "script_code": SCRIPT,
                    "assignment_mode": "replicate",
                    "agent_selector": {"agent_ids": [NEW_NAME]},
                }
            ],
            overwrite=False,
            actor_is_admin=True,
        )
        assert result["created"] == 1, result
        await admin.flush()

    outcome = await _race(
        worker_db, import_, _update(renamed, AgentUpdate(agent_name=NEW_NAME))
    )

    assert outcome in ("refused", "busy")
    assert (await _stored_agent(worker_db, renamed)).agent_name == "plain-host"
    assert await _reaching(worker_db, renamed) == set()


async def test_an_editors_retag_waits_for_a_bulk_retype_to_a_placed_synthetic(
    worker_db,
):
    owner = await _agent(worker_db)
    retagged = await _agent(worker_db, tags=["role:db"])
    async with worker_db() as s:
        check = make_check(
            agent_id=owner,
            display_name="browse",
            check_type="http",
            target=TARGET,
            assignment_mode="replicate",
            agent_selector={"tags": [TAG]},
        )
        s.add(check)
        await s.commit()
        check_id = check.id

    async def retype(admin: AsyncSession) -> None:
        result = await CheckCoreService.bulk_modify(
            admin,
            [check_id],
            CheckUpdate(check_type="synthetic", script_code=SCRIPT),
            actor_is_admin=True,
        )
        assert result["success_count"] == 1, result
        await admin.flush()

    outcome = await _race(worker_db, retype, _update(retagged, AgentUpdate(tags=[TAG])))

    assert outcome in ("refused", "busy")
    assert (await _stored_agent(worker_db, retagged)).tags == ["role:db"]
    assert await _reaching(worker_db, retagged) == set()


async def test_an_editors_approval_waits_for_a_replicated_synthetic_being_created(
    worker_db,
):
    owner = await _agent(worker_db)
    pending = await _agent(worker_db, approval_status="pending", tags=[TAG])

    async def approve(s: AsyncSession) -> str:
        await AgentCoreService.approve_agent(s, pending, actor_is_admin=False)
        await s.flush()
        return "approved"

    outcome = await _race(
        worker_db, _create_replicated(owner, {"tags": [TAG]}), approve
    )

    assert outcome in ("refused", "busy")
    assert (await _stored_agent(worker_db, pending)).approval_status == "pending"


async def test_an_editors_rename_is_answered_busy_past_its_wait(worker_db):
    owner = await _agent(worker_db)
    renamed = await _agent(worker_db, agent_name="plain-host")
    started = time.monotonic()

    outcome = await _race(
        worker_db,
        _create_replicated(owner, {"agent_ids": [NEW_NAME]}),
        _update(renamed, AgentUpdate(agent_name=NEW_NAME)),
        hold=LONG_HOLD_SECONDS,
    )

    assert outcome == "busy"
    assert time.monotonic() - started < 5 + LONG_HOLD_SECONDS
    assert (await _stored_agent(worker_db, renamed)).agent_name == "plain-host"


async def test_an_admins_rename_beside_the_creation_is_made(worker_db):
    owner = await _agent(worker_db)
    renamed = await _agent(worker_db, agent_name="plain-host")

    outcome = await _race(
        worker_db,
        _create_replicated(owner, {"agent_ids": [NEW_NAME]}),
        _update(renamed, AgentUpdate(agent_name=NEW_NAME), actor_is_admin=True),
    )

    assert outcome == "changed"
    assert (await _stored_agent(worker_db, renamed)).agent_name == NEW_NAME
    assert len(await _reaching(worker_db, renamed)) == 1


async def test_an_editors_rename_outside_the_selector_is_made(worker_db):
    owner = await _agent(worker_db)
    renamed = await _agent(worker_db, agent_name="plain-host")

    outcome = await _race(
        worker_db,
        _create_replicated(owner, {"agent_ids": [NEW_NAME]}),
        _update(renamed, AgentUpdate(agent_name="db-host")),
    )

    assert outcome == "changed"
    assert (await _stored_agent(worker_db, renamed)).agent_name == "db-host"
    assert await _reaching(worker_db, renamed) == set()
