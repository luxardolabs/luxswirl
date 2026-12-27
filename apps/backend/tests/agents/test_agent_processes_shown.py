"""What an agent holds is shown where people look: /metrics, its card, fleet_health."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.agent_processes import FAR_OVER
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from test_agent_stopped_cleanly import _agent, _beat, _card, _series, _stop

pytestmark = pytest.mark.integration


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


SAID = {
    "luxswirl_agent_subprocesses": ("subprocess_count", 12),
    "luxswirl_agent_open_file_descriptors": ("open_file_descriptors", 80),
    "luxswirl_agent_file_descriptor_limit": ("fd_limit_soft", 65536),
    "luxswirl_agent_container_processes": ("container_processes", 340),
    "luxswirl_agent_container_process_limit": ("container_process_limit", 4096),
}


async def test_the_figures_are_on_metrics_until_the_agent_stops(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "holds")
    await _beat(db, agent, **dict(SAID.values()))
    for series, (_, value) in SAID.items():
        assert await _series(web, series, "holds") == str(float(value)), series

    await _stop(db, agent)
    for series in SAID:
        assert await _series(web, series, "holds") is None, series


async def test_an_agent_that_says_none_has_no_series(
    web: AsyncClient, db: AsyncSession
) -> None:
    """An older one, or one whose container has no limit."""
    agent = await _agent(db, "says-none")
    await _beat(db, agent, subprocess_count=3)
    assert await _series(web, "luxswirl_agent_subprocesses", "says-none") == "3.0"
    limit = "luxswirl_agent_container_process_limit"
    assert await _series(web, limit, "says-none") is None


async def test_the_series_go_with_the_agents_name(
    web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "was-named")
    await _beat(db, agent, **dict(SAID.values()))
    agent.agent_name = "is-named"
    await db.flush()
    for series in SAID:
        assert await _series(web, series, "was-named") is None, series


@pytest.mark.parametrize(("held", "said"), [(FAR_OVER, False), (FAR_OVER + 1, True)])
async def test_far_too_many_processes_are_said_in_words(
    held: int, said: bool, web: AsyncClient, db: AsyncSession
) -> None:
    agent = await _agent(db, "leaks")
    await _beat(db, agent, subprocess_count=held)

    assert (f"{held} processes held: far too many" in await _card(web, "leaks")) is said
    problems = [
        problem
        for each in (await InsightCoreService.fleet_health(db)).agents
        if each.agent_id == agent.id
        for problem in each.problems
    ]
    assert any(p.startswith(f"Holds {held} processes") for p in problems) is said
