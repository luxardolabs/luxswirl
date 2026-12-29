"""Every path that removes an agent closes its jobs, without deadlocks.

The stale-agent cleanup fails a deleted agent's open jobs; a delete racing
the agent's heartbeat dispatch or a job result neither deadlocks nor leaves a
job open; and a revoke fails the old row's pending jobs, since the install
registers again as a new agent.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.crud.agent_crud import AgentCRUD
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.job_schema import JobCreate, JobResultSubmit
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.cleanup_core_service import delete_stale_agents
from app.services.core.job_core_service import JobCoreService
from fixtures.factories import make_agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

OPEN = [JobStatus.PENDING, JobStatus.ASSIGNED, JobStatus.RUNNING]


async def _agent_with_open_jobs(
    db: AsyncSession, **agent: Any
) -> tuple[UUID, list[UUID]]:
    row = make_agent(approval_status="active", api_key_hash="x", **agent)
    db.add(row)
    await db.flush()
    ids = []
    for status in OPEN:
        job = Job(
            job_type=JobType.NETWORK_SCAN, agent_id=row.id, params={}, status=status
        )
        db.add(job)
        await db.flush()
        ids.append(job.id)
    return row.id, ids


async def _statuses(db: AsyncSession, ids: list[UUID]) -> list[str]:
    rows = (await db.execute(select(Job.id, Job.status).where(Job.id.in_(ids)))).all()
    by_id = {r.id: str(r.status) for r in rows}
    return [by_id[i] for i in ids]


# -- 1. the stale-agent cleanup deletes agents without failing their jobs -----


async def test_delete_agent_fails_open_jobs(db: AsyncSession) -> None:
    agent_id, ids = await _agent_with_open_jobs(db)
    await AgentCoreService.delete_agent(db, agent_id, actor_is_admin=True)
    assert await _statuses(db, ids) == ["failed"] * 3


async def test_stale_cleanup_fails_the_deleted_agents_open_jobs(
    db: AsyncSession,
) -> None:
    old = utc_now() - timedelta(days=40)
    agent_id, ids = await _agent_with_open_jobs(db, last_seen=old)

    assert await delete_stale_agents(db, utc_now() - timedelta(days=30)) == 1

    # The agent is gone (Job.agent_id has no foreign key): its jobs stay
    # pending/assigned/running forever, never dispatched, never closed.
    assert await _statuses(db, ids) == ["failed"] * 3


# -- 2. a revoke strands the pending jobs of a row the install abandons ------


async def test_revoke_fails_pending_jobs_of_the_abandoned_row(
    db: AsyncSession,
) -> None:
    agent_id, ids = await _agent_with_open_jobs(db)
    await AgentKeyCoreService.revoke_agent_key(db, agent_id)
    # The install registers again under a new id (register_again_after_revoke):
    # this row never heartbeats with a key again, so its pending job never runs.
    assert await _statuses(db, ids) == ["failed"] * 3


# -- 3. delete_agent's job failure deadlocks against an agent request --------


async def _seed(worker_db: Any) -> tuple[UUID, UUID]:
    async with worker_db() as s:
        agent = make_agent(approval_status="active", api_key_hash="x")
        s.add(agent)
        await s.flush()
        job = await JobCoreService.create_job(
            s,
            JobCreate(
                job_type="network_scan",
                agent_id=agent.id,
                params={"subnet": "10.0.0.0/30"},
            ),
            created_by="tests",
        )
        await s.commit()
        return agent.id, job.id


async def _race_delete(worker_db: Any, agent_id: UUID, first: Any, then: Any) -> None:
    """`first` holds the agent's row as an agent request does; a delete starts
    and blocks on it; `then` finishes the request's work on the job."""
    errors: list[BaseException] = []
    async with worker_db() as a:
        await first(a)

        async def delete() -> None:
            async with worker_db() as b:
                try:
                    await AgentCoreService.delete_agent(
                        b, agent_id, actor_is_admin=True
                    )
                    await b.commit()
                except Exception as exc:
                    errors.append(exc)

        task = asyncio.create_task(delete())
        await asyncio.sleep(1.0)  # the delete has failed the job, waits on the row
        try:
            await then(a)
            await a.commit()
        except Exception as exc:
            errors.append(exc)
        await task
    assert not errors, [type(e).__name__ + ": " + str(e)[:200] for e in errors]


async def test_delete_vs_heartbeat_dispatch_does_not_deadlock(worker_db: Any) -> None:
    agent_id, _job_id = await _seed(worker_db)

    async def first(a: AsyncSession) -> None:
        await AgentCRUD.lock_without_key(a, agent_id)  # process_heartbeat's lock

    async def then(a: AsyncSession) -> None:
        await JobCoreService.get_jobs_for_dispatch(a, agent_id)

    await _race_delete(worker_db, agent_id, first, then)


async def test_delete_vs_job_result_does_not_deadlock(worker_db: Any) -> None:
    agent_id, job_id = await _seed(worker_db)
    async with worker_db() as s:
        await JobCoreService.update_job_status(s, job_id, JobStatus.RUNNING)
        await s.commit()

    async def first(a: AsyncSession) -> None:
        await AgentCRUD.key_share_admission(a, agent_id)  # require_still_admitted

    async def then(a: AsyncSession) -> None:
        await JobCoreService.submit_job_result(
            a, job_id, JobResultSubmit(status=JobStatus.COMPLETED, result={})
        )

    await _race_delete(worker_db, agent_id, first, then)


async def test_pause_vs_job_result_serialises(worker_db: Any) -> None:
    """Pause locks the agent's row before the jobs: no cycle."""
    agent_id, job_id = await _seed(worker_db)
    async with worker_db() as s:
        await JobCoreService.update_job_status(s, job_id, JobStatus.RUNNING)
        await s.commit()
    errors: list[BaseException] = []
    async with worker_db() as a:
        await AgentCRUD.key_share_admission(a, agent_id)

        async def pause() -> None:
            async with worker_db() as b:
                await AgentCoreService.pause_agent(b, agent_id, reason="x")
                await b.commit()

        task = asyncio.create_task(pause())
        await asyncio.sleep(1.0)
        await JobCoreService.submit_job_result(
            a, job_id, JobResultSubmit(status=JobStatus.COMPLETED, result={})
        )
        await a.commit()
        await task
    async with worker_db() as s:
        job = await s.get(Job, job_id)
        assert job is not None and job.status == JobStatus.COMPLETED
    assert not errors
