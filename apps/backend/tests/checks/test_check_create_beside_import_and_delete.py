"""A single check create beside an import and beside an agent delete.

A plain create goes through while an import holds the agent's check names
(it takes no names hold), and a create of a child whose parent's agent is
being deleted, on the same agent or another, never deadlocks and is refused
cleanly (the parent not found) rather than failing on its foreign key.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID

import pytest
from app.core.exceptions import (
    AgentNotFoundException,
    CheckBusyException,
    ValidationException,
)
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.schemas.check_schema import CheckCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.commit()
        return agent.id


def _plain(name: str, parent: UUID | None = None) -> CheckCreate:
    return CheckCreate(
        display_name=name,
        check_type="tcp",
        target="192.0.2.10:443",
        interval_seconds=60,
        timeout_seconds=5,
        depends_on_check_id=parent,
    )


async def _hold_names(worker_db: Any, agent_id: UUID, seconds: float, ready) -> None:
    """What a long import / bulk create / scan-to-checks job holds for its run."""
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 0"))
        assert await CheckCRUD.hold_names(s, agent_id)
        ready.set()
        await asyncio.sleep(seconds)
        await s.rollback()


async def _request_create(worker_db: Any, agent_id: UUID) -> tuple[str, float]:
    started = time.monotonic()
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = '5s'"))
        try:
            await CheckCoreService.create_check(s, agent_id, _plain("single"))
            await s.commit()
            return "done", time.monotonic() - started
        except Exception as exc:  # the outcome is what is asserted
            await s.rollback()
            return type(exc).__name__, time.monotonic() - started


# -- 1. a plain single create during an import on the agent ------------------


async def test_single_create_during_import_on_same_agent(worker_db: Any) -> None:
    """Before cc3ebd9d a plain (non-synthetic) create took no names hold and
    went through while an import ran; now it is refused busy after 3 s."""
    agent_id = await _agent(worker_db)
    ready = asyncio.Event()
    holder = asyncio.create_task(_hold_names(worker_db, agent_id, 6, ready))
    await ready.wait()
    outcome, waited = await _request_create(worker_db, agent_id)
    await holder
    assert outcome == "done", (outcome, waited)


async def test_single_create_during_import_on_other_agent(
    worker_db: Any,
) -> None:
    agent_id = await _agent(worker_db)
    other = await _agent(worker_db)
    ready = asyncio.Event()
    holder = asyncio.create_task(_hold_names(worker_db, other, 6, ready))
    await ready.wait()
    outcome, waited = await _request_create(worker_db, agent_id)
    await holder
    assert outcome == "done", (outcome, waited)


# -- 2. delete of agent X vs a create on agent A whose parent is on X --------


async def _delete_vs_cross_agent_child(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, cross: bool
) -> list[str]:
    owner = await _agent(worker_db)
    child_agent = await _agent(worker_db) if cross else owner
    async with worker_db() as s:
        parent = make_check(agent_id=owner)
        s.add(parent)
        await s.commit()
        parent_id = parent.id

    holding = asyncio.Event()
    real_lock = AgentCRUD.lock

    async def paused_lock(db: AsyncSession, locked_id: UUID) -> None:
        holding.set()
        await asyncio.sleep(1.0)
        await real_lock(db, locked_id)

    monkeypatch.setattr(AgentCRUD, "lock", paused_lock)
    errors: list[str] = []

    async def delete() -> None:
        async with worker_db() as b:
            try:
                await AgentCoreService.delete_agent(b, owner, actor_is_admin=True)
                await b.commit()
            except Exception as exc:
                errors.append("delete: " + type(exc).__name__ + str(exc)[:200])

    task = asyncio.create_task(delete())
    await asyncio.wait_for(holding.wait(), 10)
    async with worker_db() as a:
        try:
            await CheckCoreService.create_check(
                a, child_agent, _plain("child", parent_id), skip_config_update=True
            )
            await a.commit()
        except AgentNotFoundException, CheckBusyException, ValidationException:
            pass  # a domain refusal is the right outcome
        except Exception as exc:
            errors.append("create: " + type(exc).__name__ + str(exc)[:200])
    await task
    return errors


async def test_delete_vs_create_child_on_other_agent(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _delete_vs_cross_agent_child(worker_db, monkeypatch, cross=True)
    assert not errors, errors


async def test_delete_vs_create_child_same_agent(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _delete_vs_cross_agent_child(worker_db, monkeypatch, cross=False)
    assert not errors, errors
