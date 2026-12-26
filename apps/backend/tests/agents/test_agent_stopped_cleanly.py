"""An agent that said it was stopping is told apart from one that went silent.

Nothing read the shutdown heartbeat's word but the failover of distribute checks, so a
stopped agent's card read online until its threshold and then as a crash, and its
backlog and dead letters read 0 while they were still on its disk.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.liveness import stopped_at
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.enum_model import AgentStatus, JobStatus, JobType
from app.models.job_model import Job
from app.schemas.agent_schema import AgentHeartbeat, AgentHeartbeatResponse
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ONLINE_DOT = "bg-status-success animate-pulse"
STALE = "border-yellow-500/30"
RUN = uuid4()


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.update_setting(db, "metrics.auth_required", False)
    limiter.reset()
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


async def _agent(db: AsyncSession, name: str, **fields: Any) -> Agent:
    agent = make_agent(agent_name=name, heartbeat_interval=60, **fields)
    db.add(agent)
    await db.flush()
    return agent


async def _beat(
    db: AsyncSession, agent: Agent, **fields: Any
) -> AgentHeartbeatResponse:
    return await AgentCoreService.process_heartbeat(
        db,
        agent.id,
        AgentHeartbeat(agent_id=agent.id, timestamp=utc_now(), **fields),
        using_agent_key=True,
        verified_key_hash=agent.api_key_hash,
        verified_secret_hash=None,
    )


async def _stop(db: AsyncSession, agent: Agent, **fields: Any) -> None:
    await _beat(
        db,
        agent,
        **{
            "status": AgentStatus.OFFLINE,
            "is_shutdown": True,
            "agent_run_id": RUN,
            **fields,
        },
    )


async def _card(web: AsyncClient, name: str) -> str:
    page = (await web.get("/agents")).text
    start = page.rfind('<div class="card p-6', 0, page.index(name))
    end = page.find('<div class="card p-6', start + 1)
    return page[start : end if end > 0 else None]


async def _series(web: AsyncClient, name: str, label: str) -> str | None:
    text = (await web.get("/metrics")).text
    found = re.search(rf'^{name}\{{agent="{label}"\}} (\S+)$', text, re.M)
    return found.group(1) if found else None


async def test_a_stopped_agents_card_says_so_at_once_and_a_start_ends_it(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "stop-card")
    await _beat(db, agent, agent_run_id=RUN)
    running = await _card(web, "stop-card")
    assert ONLINE_DOT in running and "stopped cleanly" not in running

    await _stop(db, agent)
    stopped = await _card(web, "stop-card")
    assert "stopped cleanly" in stopped
    assert ONLINE_DOT not in stopped and STALE not in stopped
    assert "went silent" not in stopped

    await _beat(db, agent, agent_run_id=uuid4())
    started = await _card(web, "stop-card")
    assert ONLINE_DOT in started and "stopped cleanly" not in started


async def test_a_long_stopped_agent_is_still_one_that_was_stopped(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "old-stop")
    await _stop(db, agent)
    agent.last_seen = utc_now() - timedelta(days=3)
    await db.flush()

    card = await _card(web, "old-stop")
    assert "stopped cleanly" in card
    assert "went silent" not in card and STALE not in card


async def test_an_agent_that_went_silent_is_no_clean_stop(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "cut-off")
    await _beat(db, agent, agent_run_id=RUN)
    agent.last_seen = utc_now() - timedelta(minutes=30)
    await db.flush()

    card = await _card(web, "cut-off")
    assert "went silent" in card and STALE in card
    assert "stopped cleanly" not in card
    assert (await AgentCoreService.get_agent(db, agent.id)).stopped_at is None


async def test_the_api_and_fleet_health_tell_them_apart(db: AsyncSession) -> None:
    agent = await _agent(db, "api-stop")
    await _stop(db, agent)
    read = await AgentCoreService.get_agent(db, agent.id)
    assert read.stopped_at == read.last_seen
    # Online still goes by the one threshold every reader uses.
    assert read.is_online

    agent.last_seen = utc_now() - timedelta(hours=1)
    await db.flush()
    (trouble,) = [
        each
        for each in (await InsightCoreService.fleet_health(db)).agents
        if each.agent_id == agent.id
    ]
    assert any("was stopped" in problem for problem in trouble.problems)


async def test_a_heartbeat_read_after_its_run_stopped_changes_nothing(
    db: AsyncSession,
) -> None:
    """The last regular one can be on its way as the agent stops."""
    agent = await _agent(db, "late-beat")
    await _stop(db, agent, dead_letter_count=2, stored_reports_count=4)

    await _beat(db, agent, agent_run_id=RUN, dead_letter_count=0)
    assert stopped_at(agent) is not None
    assert (agent.stored_reports_count, agent.dead_letter_count) == (4, 2)

    # Another run, or an agent too old to name its run, is one that started.
    await _beat(db, agent, dead_letter_count=0)
    assert stopped_at(agent) is None


async def test_the_figures_of_a_stop_are_kept(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "figures")
    await _beat(db, agent, stored_reports_count=1, dead_letter_count=1)

    await _stop(db, agent, stored_reports_count=5, dead_letter_count=3)

    assert (agent.stored_reports_count, agent.dead_letter_count) == (5, 3)
    assert await _series(web, "luxswirl_agent_stored_reports", "figures") == "5.0"
    assert await _series(web, "luxswirl_agent_dead_letters", "figures") == "3.0"


async def test_an_older_agents_stop_leaves_the_figures_as_they_were(
    db: AsyncSession,
) -> None:
    """It says 0 stored and no dead-letter count, whatever it holds."""
    agent = await _agent(db, "older-stop")
    await _beat(
        db,
        agent,
        stored_reports_count=7,
        stored_reports_oldest_timestamp=1_760_000_000.0,
        dead_letter_count=2,
    )

    await _stop(db, agent, stored_reports_count=0)

    assert stopped_at(agent) is not None
    assert agent.stored_reports_count == 7
    assert agent.stored_reports_oldest_timestamp == 1_760_000_000.0
    assert agent.dead_letter_count == 2


async def test_an_agent_that_reports_no_dead_letters_has_no_series(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "no-figure")
    await _beat(db, agent, dead_letter_count=4)
    assert await _series(web, "luxswirl_agent_dead_letters", "no-figure") == "4.0"

    await _beat(db, agent)  # an older version put back
    assert await _series(web, "luxswirl_agent_dead_letters", "no-figure") is None
    assert await _series(web, "luxswirl_agent_stored_reports", "no-figure") == "0.0"


async def test_a_stopping_agent_is_handed_no_job(db: AsyncSession) -> None:
    """It would never run it: the job waits for the agent's next start."""
    agent = await _agent(db, "stop-job")
    job = Job(
        agent_id=agent.id,
        job_type=JobType.NETWORK_SCAN,
        params={"target": "192.0.2.0/30"},
        status=JobStatus.PENDING,
    )
    db.add(job)
    await db.flush()

    await _stop(db, agent)
    await db.refresh(job)
    assert job.status == JobStatus.PENDING

    answer = await _beat(db, agent, agent_run_id=uuid4())
    assert [each["job_id"] for each in answer.jobs] == [job.id]
