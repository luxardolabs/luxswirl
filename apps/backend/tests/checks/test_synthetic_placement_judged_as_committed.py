"""An editor's agent rename or retag is judged on the agent and the checks as
committed once the placement lock and the agent's row are held.

The agent (with its own checks) is read before the lock is waited for; the
judgement reads the agent again under its row lock and every check as stored
(`synthetic_checks_reaching`), so neither an admin's change of a check the
agent owns nor an admin's retag of the agent made meanwhile is judged from
that earlier read.
"""

from __future__ import annotations

import asyncio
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
from fixtures.factories import make_agent, make_check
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
TAG = "role:browser"


async def _agent(worker_db, **fields: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**fields)
        s.add(agent)
        await s.commit()
        return agent.id


async def _check(worker_db, owner: UUID, **fields: Any) -> UUID:
    async with worker_db() as s:
        check = make_check(agent_id=owner, display_name="browse", **fields)
        s.add(check)
        await s.commit()
        return check.id


async def _stored_agent(worker_db, agent_id: UUID) -> Agent:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        s.expunge(agent)
        return agent


async def _reaching(worker_db, agent_id: UUID) -> set[UUID]:
    async with worker_db() as s:
        agent = await AgentCoreService.get_agent_by_id(s, agent_id)
        return await AgentAssignmentCoreService.synthetic_checks_reaching(s, agent)


async def _race(
    worker_db,
    admin_write: Callable[[AsyncSession], Awaitable[None]],
    editor_change: Callable[[AsyncSession], Awaitable[Any]],
    *,
    hold: float = HOLD_SECONDS,
) -> Any:
    """Hold `admin_write` open (flushed) while `editor_change` starts, then
    commit it; "refused" or "busy" when the editor's change raised."""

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


def _reselect(check_id: UUID, selector: dict[str, Any]):
    async def write(admin: AsyncSession) -> None:
        await CheckCoreService.update_check(
            admin,
            check_id,
            CheckUpdate(agent_selector=selector),
            actor_is_admin=True,
        )
        await admin.flush()

    return write


async def test_an_editors_retag_sees_a_reselect_of_the_agents_own_synthetic(worker_db):
    """The retagged agent owns the replicate synthetic check an admin points
    at the new tag. The editor read that check with the agent before waiting
    for the placement lock; the judgement reads it as the admin committed it,
    and the retag that would put it on the agent is refused."""
    retagged = await _agent(worker_db, tags=["role:db"])
    check_id = await _check(
        worker_db,
        retagged,
        check_type="synthetic",
        target=TARGET,
        script_code=SCRIPT,
        assignment_mode="replicate",
        agent_selector={"tags": ["role:elsewhere"]},
    )

    outcome = await _race(
        worker_db,
        _reselect(check_id, {"tags": [TAG]}),
        _update(retagged, AgentUpdate(tags=[TAG])),
    )

    assert outcome in ("refused", "busy"), (
        f"editor's retag was {outcome!r}; the agent now runs synthetic "
        f"{await _reaching(worker_db, retagged)}"
    )
    assert await _reaching(worker_db, retagged) == set()


async def test_an_editors_retag_sees_a_retype_of_the_agents_own_check(worker_db):
    """The same through a retype: the agent owns an http replicate check on
    the tag; the admin makes it synthetic while the editor adds the tag."""
    retagged = await _agent(worker_db, tags=["role:db"])
    check_id = await _check(
        worker_db,
        retagged,
        check_type="http",
        target=TARGET,
        assignment_mode="replicate",
        agent_selector={"tags": [TAG]},
    )

    async def retype(admin: AsyncSession) -> None:
        await CheckCoreService.update_check(
            admin,
            check_id,
            CheckUpdate(check_type="synthetic", script_code=SCRIPT),
            actor_is_admin=True,
        )
        await admin.flush()

    outcome = await _race(worker_db, retype, _update(retagged, AgentUpdate(tags=[TAG])))

    assert outcome in ("refused", "busy"), (
        f"editor's retag was {outcome!r}; the agent now runs synthetic "
        f"{await _reaching(worker_db, retagged)}"
    )
    assert await _reaching(worker_db, retagged) == set()


async def test_an_editors_retag_sees_a_reselect_of_another_agents_synthetic(worker_db):
    """The same race with the check owned by another agent is refused."""
    owner = await _agent(worker_db)
    retagged = await _agent(worker_db, tags=["role:db"])
    check_id = await _check(
        worker_db,
        owner,
        check_type="synthetic",
        target=TARGET,
        script_code=SCRIPT,
        assignment_mode="replicate",
        agent_selector={"tags": ["role:elsewhere"]},
    )

    outcome = await _race(
        worker_db,
        _reselect(check_id, {"tags": [TAG]}),
        _update(retagged, AgentUpdate(tags=[TAG])),
    )

    assert outcome in ("refused", "busy")
    assert await _reaching(worker_db, retagged) == set()


async def test_an_editors_retag_sees_an_admins_retag_out_of_the_selector(worker_db):
    """The agent carries TAG, so a replicate synthetic check (another agent's)
    reaches it. An admin retags it off TAG while an editor sets its tags to
    [TAG, extra]: the editor's change waits for the agent's row and is judged
    on the admin's tags, so it is refused rather than putting the synthetic
    check back on the agent."""
    owner = await _agent(worker_db)
    agent = await _agent(worker_db, tags=[TAG])
    await _check(
        worker_db,
        owner,
        check_type="synthetic",
        target=TARGET,
        script_code=SCRIPT,
        assignment_mode="replicate",
        agent_selector={"tags": [TAG]},
    )
    assert len(await _reaching(worker_db, agent)) == 1

    outcome = await _race(
        worker_db,
        _update(agent, AgentUpdate(tags=["role:db"]), actor_is_admin=True),
        _update(agent, AgentUpdate(tags=[TAG, "role:extra"])),
    )

    stored = (await _stored_agent(worker_db, agent)).tags
    assert outcome in ("refused", "busy"), (
        f"editor's retag was {outcome!r}; stored tags {stored}, reaching "
        f"{await _reaching(worker_db, agent)}"
    )
    assert await _reaching(worker_db, agent) == set()


async def test_an_editors_retag_after_an_admins_retag_is_refused(worker_db):
    """The admin's retag committed first: the editor's retag onto TAG is
    refused."""
    owner = await _agent(worker_db)
    agent = await _agent(worker_db, tags=[TAG])
    await _check(
        worker_db,
        owner,
        check_type="synthetic",
        target=TARGET,
        script_code=SCRIPT,
        assignment_mode="replicate",
        agent_selector={"tags": [TAG]},
    )
    async with worker_db() as s:
        await _update(agent, AgentUpdate(tags=["role:db"]), actor_is_admin=True)(s)
        await s.commit()
    async with worker_db() as s:
        with pytest.raises(AuthorizationException):
            await _update(agent, AgentUpdate(tags=[TAG, "role:extra"]))(s)
        await s.rollback()
    assert await _reaching(worker_db, agent) == set()


async def _editor_outcome(worker_db, change) -> Any:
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


async def test_an_editors_retag_outside_the_selector_is_made(worker_db):
    owner = await _agent(worker_db)
    agent = await _agent(worker_db, tags=["role:db"])
    async with worker_db() as s:
        s.add(
            make_check(
                agent_id=owner,
                display_name="browse",
                check_type="synthetic",
                target=TARGET,
                script_code=SCRIPT,
                assignment_mode="replicate",
                agent_selector={"tags": [TAG]},
            )
        )
        await s.commit()

    # Not in the selector, tags kept out of it: allowed and reach stays empty.
    outcome = await _editor_outcome(
        worker_db, _update(agent, AgentUpdate(tags=["role:db", "extra"]))
    )
    assert outcome == "changed"
    assert await _reaching(worker_db, agent) == set()


async def test_an_editor_cannot_undo_an_admins_removal_from_a_selector_while_waiting(
    worker_db,
):
    owner = await _agent(worker_db)
    holder_owner = await _agent(worker_db)
    agent = await _agent(worker_db, tags=[TAG])
    async with worker_db() as s:
        check = make_check(
            agent_id=owner,
            display_name="browse",
            check_type="synthetic",
            target=TARGET,
            script_code=SCRIPT,
            assignment_mode="replicate",
            agent_selector={"tags": [TAG]},
        )
        s.add(check)
        await s.commit()
        check_id = check.id
    assert await _reaching(worker_db, agent) == {check_id}

    async with worker_db() as holder:
        # An admin write holding the placement lock.
        await _create_replicated(holder_owner, {"agent_ids": ["elsewhere"]})(holder)
        # The editor's edit (keeping TAG, so judged unchanged) reads the agent,
        # then waits for the placement lock.
        task = asyncio.create_task(
            _editor_outcome(worker_db, _update(agent, AgentUpdate(tags=[TAG, "extra"])))
        )
        await asyncio.sleep(0.5)
        # Meanwhile an admin takes the agent out of the synthetic selector.
        async with worker_db() as admin:
            await AgentCoreService.update_agent(
                admin, agent, AgentUpdate(tags=["role:db"]), actor_is_admin=True
            )
            await admin.commit()
        assert await _reaching(worker_db, agent) == set()
        await asyncio.sleep(0.2)
        await holder.commit()
    outcome = await asyncio.wait_for(task, 10)

    # The editor's write must not put the agent back in the selector.
    assert (outcome, await _reaching(worker_db, agent)) != ("changed", {check_id})
    assert await _reaching(worker_db, agent) == set()
