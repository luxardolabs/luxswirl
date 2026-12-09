"""The synthetic placement lock is taken only by what can move a synthetic
check placed by selector, so ordinary agent edits never wait for it.

An agent edit takes it only when it changes the agent's name or tags (the web
form posts both as they are with every edit); an import takes it only for a
synthetic entry placed by selector (or an overwrite of an agent owning one),
not for a manual synthetic entry, which holds the agent's synthetic guard
alone. An approval takes it at once when no such write is in flight.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import AuthorizationException, CheckBusyException
from app.schemas.agent_schema import AgentUpdate
from app.schemas.check_schema import CheckCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOLD_SECONDS = 1
LONG_HOLD_SECONDS = 4
FINISH_SECONDS = 10

TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _import_manual_synthetic(admin: AsyncSession, owner: UUID) -> None:
    """An admin import of one MANUAL synthetic check: no selector anywhere."""
    result = await CheckTransferCoreService.bulk_import_checks(
        admin,
        owner,
        [
            {
                "name": "browse-manual",
                "check_type": "synthetic",
                "target": TARGET,
                "script_code": SCRIPT,
                "assignment_mode": "manual",
            }
        ],
        overwrite=False,
        actor_is_admin=True,
    )
    assert result["created"] == 1, result
    await admin.flush()


async def _editor(worker_db, change) -> Any:
    async with worker_db() as s:
        try:
            outcome = await change(s)
        except AuthorizationException:
            await s.rollback()
            return "refused"
        except CheckBusyException:
            await s.rollback()
            return "busy"
        await s.commit()
        return outcome


def _update(agent_id: UUID, data: AgentUpdate, *, actor_is_admin: bool = False):
    async def change(s: AsyncSession) -> str:
        await AgentCoreService.update_agent(
            s, agent_id, data, actor_is_admin=actor_is_admin
        )
        await s.flush()
        return "changed"

    return change


# What the web edit form sends for a change of the heartbeat interval alone:
# the form always posts the agent's name and tags.
def _form_edit(name: str, tags: list[str]) -> AgentUpdate:
    return AgentUpdate(agent_name=name, tags=tags, heartbeat_interval=30)


async def _race(
    worker_db,
    admin_write: Callable[[AsyncSession], Awaitable[None]],
    editor_change: Callable[[AsyncSession], Awaitable[Any]],
    *,
    hold: float = HOLD_SECONDS,
) -> Any:
    """Hold `admin_write` open (flushed) while `editor_change` starts, then
    commit it; "refused" or "busy" when the editor's change raised."""
    async with worker_db() as admin:
        await admin_write(admin)
        task = asyncio.create_task(_editor(worker_db, editor_change))
        await asyncio.sleep(hold)
        await admin.commit()
    return await asyncio.wait_for(task, FINISH_SECONDS)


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


async def test_a_web_form_edit_with_unchanged_name_and_tags_is_made_beside_a_placement(
    worker_db,
):
    """The web edit form always sends agent_name and tags
    (AgentsViewService.handle_update_agent_form). An editor changing only an
    agent's heartbeat interval, with its name and tags as they are, moves no
    synthetic check, so it takes no placement lock: it is made while an admin
    write holds the lock past a request's wait (here a selector synthetic
    created on another agent, held 4 s)."""
    owner = await _agent(worker_db)
    agent = await _agent(worker_db, agent_name="plain-host", tags=["role:db"])
    started = time.monotonic()

    outcome = await _race(
        worker_db,
        _create_replicated(owner, {"agent_ids": ["somewhere-else"]}),
        _update(
            agent,
            AgentUpdate(
                agent_name="plain-host", tags=["role:db"], heartbeat_interval=45
            ),
        ),
        hold=LONG_HOLD_SECONDS,
    )

    assert outcome == "changed", (
        f"an edit that moves nothing was {outcome!r} after "
        f"{time.monotonic() - started:.1f}s"
    )


async def test_an_edit_without_name_and_tags_is_made_beside_a_placement(worker_db):
    """The same edit without the name and tags keys (the admin API's PATCH
    shape) is made beside the held lock."""
    owner = await _agent(worker_db)
    agent = await _agent(worker_db, agent_name="plain-host", tags=["role:db"])

    outcome = await _race(
        worker_db,
        _create_replicated(owner, {"agent_ids": ["somewhere-else"]}),
        _update(agent, AgentUpdate(heartbeat_interval=45)),
        hold=LONG_HOLD_SECONDS,
    )

    assert outcome == "changed"


async def test_an_ordinary_edit_with_no_import_is_made(worker_db):
    other = await _agent(worker_db, agent_name="plain-host", tags=["role:db"])
    outcome = await _editor(
        worker_db, _update(other, _form_edit("plain-host", ["role:db"]))
    )
    assert outcome == "changed"


async def test_an_ordinary_edit_is_not_busy_during_a_manual_synthetic_import(
    worker_db,
):
    owner = await _agent(worker_db)
    other = await _agent(worker_db, agent_name="plain-host", tags=["role:db"])

    async with worker_db() as admin:
        await _import_manual_synthetic(admin, owner)
        # The import (a maintenance job, no timeout) is still running.
        outcome = await _editor(
            worker_db, _update(other, _form_edit("plain-host", ["role:db"]))
        )
        await admin.commit()

    # No synthetic check is placed by selector anywhere, and the edit changes
    # no name or tag: nothing to judge, so nothing to wait for.
    assert outcome == "changed"


async def test_an_ordinary_rename_is_not_busy_during_a_manual_synthetic_import(
    worker_db,
):
    owner = await _agent(worker_db)
    other = await _agent(worker_db, agent_name="plain-host")

    async with worker_db() as admin:
        await _import_manual_synthetic(admin, owner)
        outcome = await _editor(
            worker_db, _update(other, AgentUpdate(agent_name="db-host"))
        )
        await admin.commit()

    assert outcome == "changed"


async def test_an_ordinary_approval_is_not_busy_during_a_manual_synthetic_import(
    worker_db,
):
    owner = await _agent(worker_db)
    pending = await _agent(worker_db, approval_status="pending")

    async def approve(s: AsyncSession) -> str:
        await AgentCoreService.approve_agent(s, pending, actor_is_admin=False)
        await s.flush()
        return "approved"

    async with worker_db() as admin:
        await _import_manual_synthetic(admin, owner)
        outcome = await _editor(worker_db, approve)
        await admin.commit()

    assert outcome == "approved"
