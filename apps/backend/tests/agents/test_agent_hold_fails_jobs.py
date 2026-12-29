"""Holding an agent out fails the jobs it was handed or runs.

An agent the server holds out runs no job and reports nothing more, so the
server closes them itself, in the transaction that holds it out: pause,
disable, archive, revoke and regenerate fail its assigned and running jobs; a
delete or a revoke fails its pending ones too. A finished job is never touched, and
another agent's jobs are left alone.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from app.crud.job_crud import HELD_OUT_JOB_ERROR
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from fixtures.factories import make_agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

STATUSES = [
    JobStatus.PENDING,
    JobStatus.ASSIGNED,
    JobStatus.RUNNING,
    JobStatus.COMPLETED,
]


async def _agent_with_jobs(db: AsyncSession) -> tuple[UUID, dict[JobStatus, UUID]]:
    agent = make_agent(approval_status="active", api_key_hash="x")
    other = make_agent(approval_status="active", api_key_hash="y")
    db.add_all([agent, other])
    await db.flush()
    jobs: dict[JobStatus, UUID] = {}
    for status in STATUSES:
        mine = Job(
            job_type=JobType.NETWORK_SCAN, agent_id=agent.id, params={}, status=status
        )
        theirs = Job(
            job_type=JobType.NETWORK_SCAN, agent_id=other.id, params={}, status=status
        )
        db.add_all([mine, theirs])
        await db.flush()
        jobs[status] = mine.id
    return agent.id, jobs


async def _statuses(
    db: AsyncSession, ids: dict[JobStatus, UUID]
) -> dict[JobStatus, JobStatus]:
    rows = (
        (await db.execute(select(Job).where(Job.id.in_(ids.values())))).scalars().all()
    )
    by_id = {row.id: row for row in rows}
    for row in rows:
        await db.refresh(row)
    return {was: by_id[job_id].status for was, job_id in ids.items()}


async def _hold(db: AsyncSession, agent_id: UUID, how: str) -> None:
    if how == "pause":
        await AgentCoreService.pause_agent(db, agent_id, reason="hold")
    elif how == "disable":
        await AgentCoreService.disable_agent(db, agent_id, reason="hold")
    elif how == "archive":
        await AgentCoreService.archive_agent(db, agent_id)
    elif how == "revoke":
        await AgentKeyCoreService.revoke_agent_key(db, agent_id)
    else:
        await AgentKeyCoreService.regenerate_agent_key(db, agent_id)


@pytest.mark.parametrize("how", ["pause", "disable", "archive", "revoke", "regenerate"])
async def test_a_hold_fails_the_agents_open_jobs(db: AsyncSession, how: str) -> None:
    agent_id, jobs = await _agent_with_jobs(db)

    await _hold(db, agent_id, how)

    assert await _statuses(db, jobs) == {
        # A revoke's install registers again as a new agent: nothing runs
        # this row's waiting jobs either.
        JobStatus.PENDING: JobStatus.FAILED if how == "revoke" else JobStatus.PENDING,
        JobStatus.ASSIGNED: JobStatus.FAILED,
        JobStatus.RUNNING: JobStatus.FAILED,
        JobStatus.COMPLETED: JobStatus.COMPLETED,
    }
    failed = await db.get(Job, jobs[JobStatus.RUNNING])
    assert failed is not None
    assert failed.error == HELD_OUT_JOB_ERROR
    assert failed.completed_at is not None


async def test_a_hold_leaves_another_agents_jobs_alone(db: AsyncSession) -> None:
    agent_id, _ = await _agent_with_jobs(db)

    await AgentCoreService.pause_agent(db, agent_id, reason="hold")

    others = (
        (await db.execute(select(Job.status).where(Job.agent_id != agent_id)))
        .scalars()
        .all()
    )
    assert sorted(others) == sorted(STATUSES)


async def test_a_delete_fails_its_pending_jobs_too(db: AsyncSession) -> None:
    agent_id, jobs = await _agent_with_jobs(db)

    await AgentCoreService.delete_agent(db, agent_id, actor_is_admin=True)

    assert await _statuses(db, jobs) == {
        JobStatus.PENDING: JobStatus.FAILED,
        JobStatus.ASSIGNED: JobStatus.FAILED,
        JobStatus.RUNNING: JobStatus.FAILED,
        JobStatus.COMPLETED: JobStatus.COMPLETED,
    }
