"""An agent hears, at its next heartbeat, which jobs it runs are no longer wanted.

The heartbeat names the jobs the agent has in hand, and its answer names those of them
that were cancelled or deleted, at every heartbeat until the agent lets go of them, so a
missed one loses nothing. Another agent's job is never named, and a heartbeat that names
no job costs no statement more.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.enum_model import JobStatus
from app.models.job_model import Job
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.job_core_service import JobCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _agent(db: AsyncSession) -> tuple[UUID, str]:
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    return agent.id, key


async def _job(
    db: AsyncSession, agent_id: UUID | None, status: JobStatus = JobStatus.RUNNING
) -> UUID:
    job = Job(
        job_type="network_scan",
        agent_id=agent_id,
        params={"subnet": "192.0.2.0/30"},
        status=status,
        assigned_at=utc_now(),
        started_at=utc_now(),
    )
    db.add(job)
    await db.flush()
    return job.id


async def _told(
    client: AsyncClient, agent: tuple[UUID, str], running: list[Any] | None
) -> list[str] | None:
    """The jobs the answer to the agent's heartbeat names as cancelled."""
    beat: dict[str, Any] = {
        "agent_id": str(agent[0]),
        "timestamp": utc_now().isoformat(),
        "status": "online",
    }
    if running is not None:
        beat["running_job_ids"] = [str(job_id) for job_id in running]
    response = await client.post(
        "/api/v1/agent/heartbeat",
        json=beat,
        headers={"Authorization": f"Bearer {agent[1]}"},
    )
    assert response.status_code == 200, response.text
    told: list[str] | None = api_body(response).get("cancelled_job_ids")
    return told


async def test_a_running_job_that_was_cancelled_is_named_at_every_heartbeat(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    cancelled, wanted = await _job(db, agent[0]), await _job(db, agent[0])
    assert await _told(client, agent, [cancelled, wanted]) == []  # control

    await JobCoreService.cancel_job(db, cancelled)

    assert await _told(client, agent, [cancelled, wanted]) == [str(cancelled)]
    # The first answer may have been lost: the agent still runs it, so it is told again.
    assert await _told(client, agent, [cancelled, wanted]) == [str(cancelled)]


async def test_a_running_job_that_was_deleted_is_named(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    deleted = await _job(db, agent[0])
    await JobCoreService.delete_job(db, deleted)
    await db.flush()

    assert await _told(client, agent, [deleted]) == [str(deleted)]


async def test_no_job_of_another_runner_is_named(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent, other = await _agent(db), await _agent(db)
    theirs = await _job(db, other[0], JobStatus.CANCELLED)
    servers = await _job(db, None, JobStatus.CANCELLED)

    assert await _told(client, agent, [theirs, servers]) == []


async def test_a_job_that_ended_by_itself_is_not_named(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Its agent may still be sending the result again."""
    agent = await _agent(db)
    done = await _job(db, agent[0], JobStatus.COMPLETED)

    assert await _told(client, agent, [done]) == []


async def test_a_cancelled_job_the_agent_does_not_run_is_not_named(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    await _job(db, agent[0], JobStatus.CANCELLED)

    assert await _told(client, agent, []) == []
    assert await _told(client, agent, None) == []  # an older agent's heartbeat


async def test_a_heartbeat_with_no_job_running_costs_no_statement_more(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db)
    running = await _job(db, agent[0])
    connection = (await db.connection()).sync_connection
    assert connection is not None
    statements: list[str] = []

    def _seen(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    async def _cost(job_ids: list[UUID]) -> int:
        statements.clear()
        assert await _told(client, agent, job_ids) == []
        return len(
            [s for s in statements if s.startswith("SELECT") and "FROM jobs" in s]
        )

    event.listen(connection, "before_cursor_execute", _seen)
    try:
        assert await _cost([]) == 0
        assert statements, "the heartbeat's statements were not seen"
        assert await _cost([running]) == 1
    finally:
        event.remove(connection, "before_cursor_execute", _seen)
