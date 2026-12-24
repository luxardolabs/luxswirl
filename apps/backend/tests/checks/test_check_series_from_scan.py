"""Checks made from a scan skip a host whose generated name, type and target
belong to a check placed by selector that already runs on the agent (the two
would write one series), as they skip a name the agent has, and make the rest."""

from __future__ import annotations

import pytest
from app.models.check_model import Check
from app.models.enum_model import JobStatus
from app.schemas.job_schema import JobCreate
from app.services.core.job_core_service import JobCoreService
from app.services.core.job_to_check_core_service import (
    BulkCheckParams,
    JobToCheckCoreService,
)
from fixtures.factories import make_agent, make_check
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOSTS = {"discovered_hosts": [{"ip": "10.9.0.1"}, {"ip": "10.9.0.2"}]}


async def _setup(db: AsyncSession, *, placed: bool):
    scanner = make_agent(agent_name="adv3-scanner", tags=["adv3:lan"])
    other = make_agent(agent_name="adv3-other", tags=["adv3:lan"])
    db.add_all([scanner, other])
    await db.flush()
    if placed:
        # The gateway ping made from an earlier scan on another agent, then
        # replicated to every LAN agent (the scanner included).
        db.add(
            make_check(
                agent_id=other.id,
                display_name="ping_10_9_0_1",
                check_type="ping",
                target="10.9.0.1",
                assignment_mode="replicate",
                agent_selector={"tags": ["adv3:lan"]},
            )
        )
        await db.flush()
    job = await JobCoreService.create_job(
        db,
        JobCreate(
            job_type="network_scan",
            agent_id=scanner.id,
            params={"subnet": "10.9.0.0/24"},
        ),
        created_by="tests",
    )
    job.result = HOSTS
    job.status = JobStatus.COMPLETED
    await db.flush()
    params = BulkCheckParams(
        interval=60, timeout=10, retry_attempts=1, agent_id=scanner.id, tags=[]
    )
    return scanner.id, job.id, params


async def _made(db: AsyncSession, agent_id) -> set[str]:
    rows = await db.execute(
        select(Check.display_name).where(Check.agent_id == agent_id)
    )
    return set(rows.scalars().all())


async def test_control_scan_makes_every_host(db: AsyncSession) -> None:
    agent_id, job_id, params = await _setup(db, placed=False)
    res, err = await JobToCheckCoreService.create_ping_checks_from_job(
        db, job_id, params
    )
    assert err is None
    assert res.created_count == 2
    assert await _made(db, agent_id) == {"ping_10_9_0_1", "ping_10_9_0_2"}


async def test_a_host_a_placed_namesake_covers_is_skipped_and_the_rest_made(
    db: AsyncSession,
) -> None:
    agent_id, job_id, params = await _setup(db, placed=True)
    res, err = await JobToCheckCoreService.create_ping_checks_from_job(
        db, job_id, params
    )
    assert err is None
    assert (res.created_count, res.skipped_count) == (1, 1)
    assert await _made(db, agent_id) == {"ping_10_9_0_2"}
