"""An agent delete beside check writes and the stale cleanup's statuses.

A delete racing an editor's create of a check that depends on another of the
agent's checks does not deadlock; the stale-agent cleanup keeps a held agent
(paused, disabled, rejected, archived), spares an agent that heartbeats while
it waits, handles none and many; and a new key after a revoke keeps new jobs.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    CheckBusyException,
    ValidationException,
)
from app.crud.agent_crud import AgentCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.check_schema import CheckCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.cleanup_core_service import delete_stale_agents
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

OLD = timedelta(days=40)
CUTOFF = timedelta(days=30)


async def _seed_agent(worker_db: Any, **kw: Any) -> UUID:
    async with worker_db() as s:
        agent = make_agent(api_key_hash="x", **kw)
        s.add(agent)
        await s.flush()
        await s.commit()
        return agent.id


async def _add_job(worker_db: Any, agent_id: UUID, status: JobStatus) -> UUID:
    async with worker_db() as s:
        job = Job(
            job_type=JobType.NETWORK_SCAN, agent_id=agent_id, params={}, status=status
        )
        s.add(job)
        await s.flush()
        await s.commit()
        return job.id


# -- 1. a create of a child check vs delete_agent: deadlock -------------------


async def _delete_vs_create(
    worker_db: Any, with_parent: bool, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """A delete holding the agent's guard and checks, paused before it takes
    the agent's row, while an editor creates a check (a child of one of those
    checks, or not) through `create_check`."""
    agent_id = await _seed_agent(worker_db, approval_status="active")
    async with worker_db() as s:
        parent = make_check(agent_id=agent_id)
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
                await AgentCoreService.delete_agent(b, agent_id, actor_is_admin=True)
                await b.commit()
            except Exception as exc:
                errors.append("delete: " + type(exc).__name__ + str(exc)[:150])

    task = asyncio.create_task(delete())
    await asyncio.wait_for(holding.wait(), 10)
    async with worker_db() as a:
        try:
            await CheckCoreService.create_check(
                a,
                agent_id,
                CheckCreate(
                    display_name="child",
                    check_type="tcp",
                    target="192.0.2.10:443",
                    interval_seconds=60,
                    timeout_seconds=5,
                    depends_on_check_id=parent_id if with_parent else None,
                ),
                skip_config_update=True,
            )
            await a.commit()
        except AgentNotFoundException, CheckBusyException, ValidationException:
            pass  # waited for the delete, then refused: the right outcome
        except Exception as exc:
            errors.append("create: " + type(exc).__name__ + str(exc)[:150])
    await task
    return errors


async def test_delete_vs_create_child_check_does_not_deadlock(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _delete_vs_create(worker_db, True, monkeypatch)
    assert not errors, errors


async def test_delete_vs_create_plain_check(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors = await _delete_vs_create(worker_db, False, monkeypatch)
    assert not errors, errors


# -- 2. the stale cleanup deletes a disabled agent (the "keep it out" advice) --


async def test_stale_cleanup_keeps_a_disabled_agent(worker_db: Any) -> None:
    """A disabled agent's heartbeats are refused (403), so its last_seen never
    moves; the cleanup deletes it after 30 days and the still-running install
    then registers again as pending, which Disable was offered to prevent."""
    agent_id = await _seed_agent(
        worker_db, approval_status="disabled", last_seen=utc_now() - OLD
    )
    async with worker_db() as s:
        await delete_stale_agents(s, utc_now() - CUTOFF)
        await s.commit()
    async with worker_db() as s:
        assert await s.get(Agent, agent_id) is not None


async def test_stale_cleanup_keeps_archived(worker_db: Any) -> None:
    agent_id = await _seed_agent(
        worker_db, approval_status="archived", last_seen=utc_now() - OLD
    )
    async with worker_db() as s:
        await delete_stale_agents(s, utc_now() - CUTOFF)
        await s.commit()
    async with worker_db() as s:
        assert await s.get(Agent, agent_id) is not None


# -- 3. a heartbeat landing while the cleanup waits keeps the agent ----------


async def test_cleanup_spares_agent_that_heartbeats_meanwhile(worker_db: Any) -> None:
    agent_id = await _seed_agent(
        worker_db, approval_status="active", last_seen=utc_now() - OLD
    )
    async with worker_db() as s:
        s.add(make_check(agent_id=agent_id))
        await s.commit()
    job_id = await _add_job(worker_db, agent_id, JobStatus.PENDING)
    deleted: list[int] = []
    async with worker_db() as a:
        await AgentCRUD.lock_without_key(a, agent_id)  # process_heartbeat

        async def cleanup() -> None:
            async with worker_db() as b:
                deleted.append(await delete_stale_agents(b, utc_now() - CUTOFF))
                await b.commit()

        task = asyncio.create_task(cleanup())
        await asyncio.sleep(1.0)
        await a.execute(
            update(Agent).where(Agent.id == agent_id).values(last_seen=utc_now())
        )
        await a.commit()
        await task
    assert deleted == [0]
    async with worker_db() as s:
        assert await s.get(Agent, agent_id) is not None
        job = await s.get(Job, job_id)
        assert job is not None and job.status == JobStatus.PENDING


# -- 4. the stale cleanup and a delete by hand of the same agent -------------


# -- 5. revoke, then a new key on the same row: new jobs survive -------------


async def test_revoke_then_new_key_keeps_new_jobs(worker_db: Any) -> None:
    agent_id = await _seed_agent(worker_db, approval_status="active")
    old_job = await _add_job(worker_db, agent_id, JobStatus.PENDING)
    async with worker_db() as s:
        await AgentKeyCoreService.revoke_agent_key(s, agent_id)
        await s.commit()
    async with worker_db() as s:
        await AgentKeyCoreService.generate_agent_key(s, agent_id)
        await s.commit()
    new_job = await _add_job(worker_db, agent_id, JobStatus.PENDING)
    async with worker_db() as s:
        rows = {
            r.id: r.status
            for r in (
                await s.execute(
                    select(Job.id, Job.status).where(Job.agent_id == agent_id)
                )
            ).all()
        }
    assert rows[old_job] == JobStatus.FAILED
    assert rows[new_job] == JobStatus.PENDING


async def test_cleanup_with_no_stale_agents(db: AsyncSession) -> None:
    assert await delete_stale_agents(db, utc_now() - CUTOFF) == 0


async def test_cleanup_many_stale_agents(db: AsyncSession) -> None:
    ids = []
    for _ in range(25):
        a = make_agent(approval_status="active", last_seen=utc_now() - OLD)
        db.add(a)
        await db.flush()
        db.add(make_check(agent_id=a.id))
        db.add(
            Job(
                job_type=JobType.NETWORK_SCAN,
                agent_id=a.id,
                params={},
                status=JobStatus.RUNNING,
            )
        )
        ids.append(a.id)
    await db.flush()
    assert await delete_stale_agents(db, utc_now() - CUTOFF) == 25
    left = (await db.execute(select(Check).where(Check.agent_id.in_(ids)))).all()
    assert not left
    open_jobs = (
        await db.execute(
            select(Job).where(Job.agent_id.in_(ids), Job.status != JobStatus.FAILED)
        )
    ).all()
    assert not open_jobs
