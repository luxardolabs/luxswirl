"""The bulk check writes lock beside the stale cleanup and a single check delete.

The stale-agent cleanup deletes nothing while another bulk check write holds
the lock past its wait (the next run tries again), and deletes when it is
free; a single delete of a parent beside a bulk delete of it and a dependent
runs before or after it, never deadlocking.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException, CheckNotFoundException
from app.crud.check_crud import CheckCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.services.core.check_core_service import CheckCoreService
from app.services.core.cleanup_core_service import cleanup_stale_agents
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def _low() -> UUID:
    return UUID("00000000-0000-4000-8000-" + uuid4().hex[:12])


def _high() -> UUID:
    return UUID("ffffffff-ffff-4fff-bfff-" + uuid4().hex[:12])


async def _stale_agent(worker_db: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(
            api_key_hash="x",
            approval_status="active",
            last_seen=utc_now() - timedelta(days=40),
        )
        s.add(agent)
        await s.commit()
        return agent.id


async def _agent_exists(worker_db: Any, agent_id: UUID) -> bool:
    async with worker_db() as s:
        return (
            await s.scalar(select(Agent.id).where(Agent.id == agent_id))
        ) is not None


# -- 1. the stale cleanup runs without the lock once its wait runs out ------


async def test_stale_cleanup_deletes_when_lock_free(worker_db: Any) -> None:
    agent_id = await _stale_agent(worker_db)
    result = await cleanup_stale_agents(inactive_days=30)
    assert result["deleted"] == 1
    assert not await _agent_exists(worker_db, agent_id)


async def test_stale_cleanup_never_deletes_while_a_bulk_write_holds_the_lock(
    worker_db: Any,
) -> None:
    """An import (or agent delete, or bulk check delete) holds the server-wide
    lock. The scheduled cleanup must wait for it or refuse; it must never
    delete agents while it is held."""
    agent_id = await _stale_agent(worker_db)
    async with worker_db() as holder:
        assert await CheckCRUD.hold_bulk_check_writes(holder)
        task = asyncio.create_task(cleanup_stale_agents(inactive_days=30))
        done, _ = await asyncio.wait({task}, timeout=6)
        deleted_while_held = None
        if task in done:
            deleted_while_held = task.result()["deleted"]
        await holder.rollback()
    if task not in done:
        await task
    assert deleted_while_held in (None, 0), (
        "stale cleanup deleted agents while another bulk check write held "
        "the server-wide lock"
    )


# -- 2. a single check delete beside a bulk delete of it and its dependent --


async def _single_vs_bulk(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, pause: bool
) -> list[str]:
    child, parent = _low(), _high()
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", approval_status="active")
        s.add(agent)
        await s.commit()
        agent_id = agent.id
    async with worker_db() as s:
        s.add(make_check(agent_id=agent_id, id=parent, display_name="p"))
        await s.commit()
    async with worker_db() as s:
        s.add(
            make_check(
                agent_id=agent_id,
                id=child,
                display_name="c",
                depends_on_check_id=parent,
            )
        )
        await s.commit()

    held = asyncio.Event()
    real = CheckCRUD.load_agent

    async def paused(db: AsyncSession, check: Check) -> Any:
        held.set()
        if pause:
            await asyncio.sleep(2)
        return await real(db, check)

    monkeypatch.setattr(CheckCRUD, "load_agent", paused)
    errors: list[str] = []

    async def single() -> None:
        async with worker_db() as s:
            try:
                await CheckCoreService.delete_check(s, parent, actor_is_admin=True)
                await s.commit()
            except CheckBusyException, CheckNotFoundException:
                return
            except Exception as exc:
                errors.append("single: " + type(exc).__name__ + str(exc)[:300])

    async def bulk() -> None:
        await held.wait()
        async with worker_db() as b:
            # As the maintenance worker runs a job.
            await b.execute(text("SET LOCAL statement_timeout = 0"))
            result = await CheckCoreService.bulk_delete(
                b, [child, parent], actor_is_admin=True
            )
            await b.commit()
        for err in result.get("errors", []):
            errors.append("bulk: " + str(err)[:300])

    await asyncio.gather(single(), bulk())
    return errors


async def test_single_delete_then_bulk_delete(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _single_vs_bulk(worker_db, monkeypatch, pause=False)
    assert not [e for e in errors if "deadlock" in e.lower()], errors


async def test_single_delete_of_parent_beside_bulk_delete_does_not_deadlock(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single delete holds the parent, a bulk delete of the parent and its
    dependent holds the dependent (lower id) and waits for the parent; the
    single delete's ON DELETE SET NULL then waits for the dependent."""
    errors = await _single_vs_bulk(worker_db, monkeypatch, pause=True)
    assert not [e for e in errors if "deadlock" in e.lower()], errors
