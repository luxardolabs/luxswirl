"""An agent's status, key and name changed by two operators at once.

Through committed sessions (worker_db): the second change waits for the first
and is judged on what it committed, so it never undoes it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.exceptions import (
    AgentNotFoundException,
    DuplicateResourceException,
    ValidationException,
)
from app.crud.agent_crud import AgentCRUD
from app.models.agent_model import Agent
from app.schemas.agent_schema import AgentUpdate
from app.services.core.agent_core_service import AgentCoreService
from fixtures.factories import make_agent

pytestmark = pytest.mark.integration

type Change = Callable[[Any, UUID], Awaitable[Any]]


async def _made(worker_db: Any, **overrides: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(**overrides)
        s.add(agent)
        await s.commit()
        return agent.id


async def _row(worker_db: Any, agent_id: UUID) -> Agent | None:
    async with worker_db() as s:
        row: Agent | None = await s.get(Agent, agent_id)
        return row


async def _approve(db: Any, agent_id: UUID) -> None:
    await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)


async def _restore_then_enable(db: Any, agent_id: UUID) -> None:
    await AgentCoreService.restore_agent(db, agent_id)
    await AgentCoreService.enable_agent(db, agent_id)


async def _delete(db: Any, agent_id: UUID) -> None:
    await AgentCoreService.delete_agent(db, agent_id, actor_is_admin=True)


@pytest.mark.parametrize(
    ("start", "first", "second", "kept"),
    [
        (
            "paused",
            AgentCoreService.disable_agent,
            AgentCoreService.resume_agent,
            "disabled",
        ),
        (
            "disabled",
            AgentCoreService.archive_agent,
            AgentCoreService.enable_agent,
            "archived",
        ),
        ("pending", _approve, AgentCoreService.reject_agent, "active"),
        ("archived", _restore_then_enable, AgentCoreService.restore_agent, "active"),
        ("paused", _delete, AgentCoreService.resume_agent, None),
    ],
    ids=["resume", "enable", "reject", "restore", "resume-deleted"],
)
async def test_a_change_in_flight_is_not_undone(
    worker_db: Any, start: str, first: Change, second: Change, kept: str | None
) -> None:
    agent_id = await _made(worker_db, approval_status=start)

    async def change() -> None:
        async with worker_db() as s:
            await second(s, agent_id)
            await s.commit()

    async with worker_db() as operator:
        await first(operator, agent_id)
        call = asyncio.create_task(change())
        await asyncio.sleep(0.5)
        await operator.commit()
        outcome = (await asyncio.gather(call, return_exceptions=True))[0]

    row = await _row(worker_db, agent_id)
    assert (None if row is None else str(row.approval_status)) == kept
    refusal = AgentNotFoundException if kept is None else ValidationException
    assert isinstance(outcome, refusal), outcome


@pytest.mark.parametrize(
    ("start", "change", "status"),
    [
        ("paused", AgentCoreService.resume_agent, "active"),
        ("disabled", AgentCoreService.enable_agent, "active"),
        ("archived", AgentCoreService.restore_agent, "disabled"),
    ],
    ids=["resume", "enable", "restore"],
)
async def test_a_long_write_of_its_checks_does_not_hold_the_change_up(
    worker_db: Any, start: str, change: Change, status: str
) -> None:
    """An import holds the agent's row FOR KEY SHARE for its whole run."""
    agent_id = await _made(worker_db, approval_status=start)
    async with worker_db() as importer, worker_db() as operator:
        await AgentCRUD.key_share_admission(importer, agent_id)
        await asyncio.wait_for(change(operator, agent_id), 3)
        await operator.commit()
        await importer.rollback()
    row = await _row(worker_db, agent_id)
    assert row is not None
    assert row.approval_status == status


@pytest.mark.parametrize("in_flight", [False, True], ids=["committed", "in-flight"])
async def test_a_name_another_agent_is_taking_is_a_conflict(
    worker_db: Any, in_flight: bool
) -> None:
    one = await _made(worker_db)
    two = await _made(worker_db)
    taken = AgentUpdate(agent_name=f"same-{uuid4().hex}")

    async def rename(agent_id: UUID) -> None:
        async with worker_db() as s:
            await AgentCoreService.update_agent(s, agent_id, taken, actor_is_admin=True)
            await s.commit()

    async with worker_db() as operator:
        await AgentCoreService.update_agent(operator, one, taken, actor_is_admin=True)
        if not in_flight:
            await operator.commit()
        call = asyncio.create_task(rename(two))
        await asyncio.sleep(0.5)
        await operator.commit()
        outcome = (await asyncio.gather(call, return_exceptions=True))[0]

    assert isinstance(outcome, DuplicateResourceException), outcome
    assert "already exists" in outcome.message


async def test_an_approved_agent_carries_no_rejection_reason(worker_db: Any) -> None:
    agent_id = await _made(worker_db, approval_status="pending")
    async with worker_db() as s:
        await AgentCoreService.reject_agent(s, agent_id, "unknown host")
        await _approve(s, agent_id)
        await s.commit()
    row = await _row(worker_db, agent_id)
    assert row is not None
    assert (row.approval_status, row.status_reason) == ("active", None)
