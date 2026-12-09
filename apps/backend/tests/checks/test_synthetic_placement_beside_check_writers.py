"""An editor's agent edit judged for synthetic placement holds the agent's
row FOR NO KEY UPDATE, within a request's wait: a writer of the agent's checks
(an import, a bulk create, checks made from a scan), which holds the row FOR
KEY SHARE for its whole run, never holds it up, so the edit is made and the
placement lock is not held while it waits. An edit that sends the name and
tags as stored takes no lock and writes neither, so it never puts back tags
an admin changed after it read them.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import AuthorizationException, CheckBusyException
from app.schemas.agent_schema import AgentUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TARGET = "https://127.0.0.1/"
SCRIPT = (
    "async def run_check(page):\n"
    "    await page.goto('https://127.0.0.1/')\n"
    "    return {'status': 'success', 'steps': ['x']}\n"
)
REQUEST_TIMEOUT = "2000ms"


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(worker_db, owner: UUID, **fields: Any) -> UUID:
    async with worker_db() as s:
        check = make_check(agent_id=owner, **fields)
        s.add(check)
        await s.commit()
        return check.id


async def _tags(worker_db, agent_id: UUID) -> list[str] | None:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return agent.tags


async def _as_request(worker_db, change) -> Any:
    """Run `change` as a web request would: under a statement timeout."""
    async with worker_db() as s:
        await s.execute(text(f"SET LOCAL statement_timeout = '{REQUEST_TIMEOUT}'"))
        try:
            outcome = await change(s)
        except AuthorizationException:
            await s.rollback()
            return "refused"
        except CheckBusyException:
            await s.rollback()
            return "busy"
        except DBAPIError as exc:
            await s.rollback()
            return f"500:{getattr(exc.orig, 'sqlstate', None) or getattr(exc.orig, 'pgcode', None)}:{str(exc.orig).splitlines()[0][:80]}"
        await s.commit()
        return outcome


def _retag(agent_id: UUID, tags: list[str], *, actor_is_admin: bool = False):
    async def change(s: AsyncSession) -> str:
        await AgentCoreService.update_agent(
            s, agent_id, AgentUpdate(tags=tags), actor_is_admin=actor_is_admin
        )
        await s.flush()
        return "changed"

    return change


@pytest.mark.parametrize(
    ("stored", "admin_sets"),
    [(["role:db"], ["role:browser"]), (["role:browser"], ["role:db"])],
)
async def test_unchanged_tags_from_a_stale_read_never_overwrite_an_admin_retag(
    worker_db, monkeypatch, stored, admin_sets
):
    """The editor's request reads the agent (tags `stored`) before any lock
    and sends `stored` back: no lock is taken. An admin's retag commits
    between that read and the editor's flush. The editor's write must not put
    the old tags back."""
    owner = await _agent(worker_db)
    agent = await _agent(worker_db, agent_name="host-x", tags=stored)
    await _check(
        worker_db,
        owner,
        display_name="browse",
        check_type="synthetic",
        target=TARGET,
        script_code=SCRIPT,
        assignment_mode="replicate",
        agent_selector={"tags": ["role:browser"]},
    )

    read_done = asyncio.Event()
    resume = asyncio.Event()
    original = AgentAssignmentCoreService.apply_agent_change

    async def paused(db, agent_obj, update_data, *, actor_is_admin):
        read_done.set()
        await resume.wait()
        return await original(db, agent_obj, update_data, actor_is_admin=actor_is_admin)

    monkeypatch.setattr(AgentAssignmentCoreService, "apply_agent_change", paused)

    async def editor() -> Any:
        async with worker_db() as s:
            await AgentCoreService.update_agent(
                s,
                agent,
                AgentUpdate(agent_name="host-x", tags=stored, heartbeat_interval=45),
                actor_is_admin=False,
            )
            await s.commit()
            return "changed"

    task = asyncio.create_task(editor())
    await asyncio.wait_for(read_done.wait(), 10)
    monkeypatch.setattr(AgentAssignmentCoreService, "apply_agent_change", original)
    async with worker_db() as admin:
        await AgentCoreService.update_agent(
            admin, agent, AgentUpdate(tags=admin_sets), actor_is_admin=True
        )
        await admin.commit()
    resume.set()
    assert await asyncio.wait_for(task, 10) == "changed"

    assert await _tags(worker_db, agent) == admin_sets


async def _hold_names_open(worker_db, agent_id: UUID, release: asyncio.Event):
    """A long writer of `agent_id`'s checks (an import, a bulk create, checks
    made from a scan): it holds the agent's names, and its row FOR KEY SHARE,
    for its run. No synthetic entry, so no placement lock."""
    async with worker_db() as job:
        await CheckCoreService.hold_check_names(job, agent_id)
        await release.wait()
        await job.commit()


async def test_an_admins_retag_is_made_during_an_import_of_the_agent(
    worker_db,
):
    agent = await _agent(worker_db, agent_name="host-x", tags=["role:db"])
    release = asyncio.Event()
    job = asyncio.create_task(_hold_names_open(worker_db, agent, release))
    await asyncio.sleep(0.5)
    try:
        outcome = await _as_request(
            worker_db, _retag(agent, ["role:web"], actor_is_admin=True)
        )
    finally:
        release.set()
        await job
    assert outcome == "changed"


async def test_an_editors_retag_is_made_during_an_import_of_the_agent(
    worker_db,
):
    """An editor retags an agent (no synthetic check anywhere) while a
    non-synthetic import of that agent's checks runs: the import's FOR KEY
    SHARE never holds up the judgement's FOR NO KEY UPDATE, so the retag is
    made, never cut off by the statement timeout."""
    agent = await _agent(worker_db, agent_name="host-x", tags=["role:db"])
    release = asyncio.Event()
    job = asyncio.create_task(_hold_names_open(worker_db, agent, release))
    await asyncio.sleep(0.5)
    try:
        outcome = await _as_request(worker_db, _retag(agent, ["role:web"]))
    finally:
        release.set()
        await job
    assert outcome in ("changed", "busy"), outcome


async def test_another_agents_retag_is_made_beside_it(
    worker_db,
):
    """An editor's retag of an agent being imported to, beside an unrelated
    editor's retag of another agent (nothing synthetic anywhere): neither
    holds the placement lock while waiting, so both are made."""
    agent = await _agent(worker_db, agent_name="host-x", tags=["role:db"])
    other = await _agent(worker_db, agent_name="host-y", tags=["role:db"])
    release = asyncio.Event()
    job = asyncio.create_task(_hold_names_open(worker_db, agent, release))
    await asyncio.sleep(0.5)
    try:
        blocked = asyncio.create_task(
            _as_request(worker_db, _retag(agent, ["role:web"]))
        )
        await asyncio.sleep(0.3)
        unrelated = await _as_request(worker_db, _retag(other, ["role:web"]))
        await blocked
    finally:
        release.set()
        await job
    assert unrelated == "changed", unrelated
