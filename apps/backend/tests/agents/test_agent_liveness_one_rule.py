"""Every reader of an agent's being online uses one rule (`app.core.liveness`).

The agents page's dot, its stale highlight, `is_online` (admin API, MCP), the
delete warning and the `luxswirl_agent_up` metric all read an agent as online
while it was last seen within three of its own heartbeat intervals plus a
minute. Two settings once set the highlight and the metric apart, so one card
read online and stale at once, and the metric called an agent down that every
page called online.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.liveness import agent_live
from app.core.rate_limit import limiter
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ONLINE_DOT = "bg-status-success animate-pulse"
STALE = "border-yellow-500/30"


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


@pytest_asyncio.fixture
async def api(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.update_setting(db, "metrics.auth_required", False)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


def _card(page: str, name: str) -> str:
    """The agents page's card for the agent named `name`, up to its name."""
    start = page.index(name)
    card_start = page.rfind('<div class="card p-6', 0, start)
    return page[card_start:start]


async def _agent_up(api: AsyncClient, label: str) -> float:
    resp = await api.get("/metrics")
    assert resp.status_code == 200, resp.text
    found = re.search(
        rf'^luxswirl_agent_up\{{agent="{re.escape(label)}"\}} (\S+)$',
        resp.text,
        re.M,
    )
    assert found, resp.text[:2000]
    return float(found.group(1))


async def test_a_card_is_never_online_and_stale_at_once(
    web: AsyncClient, db: AsyncSession
) -> None:
    """Heartbeating every ten minutes, last seen seven minutes ago: online,
    so not stale."""
    db.add(
        make_agent(
            agent_name="slow-card",
            heartbeat_interval=600,
            last_seen=utc_now() - timedelta(minutes=7),
        )
    )
    await db.flush()

    page = await web.get("/agents")

    assert page.status_code == 200, page.text
    card = _card(page.text, "slow-card")
    assert ONLINE_DOT in card
    assert STALE not in card


async def test_a_card_past_its_threshold_is_offline_and_stale(
    web: AsyncClient, db: AsyncSession
) -> None:
    db.add(
        make_agent(
            agent_name="gone-card",
            heartbeat_interval=60,
            last_seen=utc_now() - timedelta(minutes=10),
        )
    )
    await db.flush()

    page = await web.get("/agents")

    card = _card(page.text, "gone-card")
    assert ONLINE_DOT not in card
    assert STALE in card


async def test_a_fresh_agents_card_is_online_and_not_stale(
    web: AsyncClient, db: AsyncSession
) -> None:
    db.add(make_agent(agent_name="fresh-card", heartbeat_interval=60))
    await db.flush()

    page = await web.get("/agents")

    card = _card(page.text, "fresh-card")
    assert ONLINE_DOT in card
    assert STALE not in card


async def test_agent_up_agrees_with_is_online(
    api: AsyncClient, db: AsyncSession
) -> None:
    """On the server's default interval (5 s), last seen two minutes ago:
    past its 75 s, down by every reader."""
    agent = make_agent(
        agent_name="metrics-off",
        heartbeat_interval=None,
        last_seen=utc_now() - timedelta(minutes=2),
    )
    db.add(agent)
    await db.flush()

    up = await _agent_up(api, "metrics-off")

    assert not agent_live(agent, utc_now())
    assert up == 0.0


async def test_agent_up_of_a_slow_agent_agrees_with_is_online(
    api: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(
        agent_name="metrics-slow",
        heartbeat_interval=600,
        last_seen=utc_now() - timedelta(minutes=7),
    )
    db.add(agent)
    await db.flush()

    up = await _agent_up(api, "metrics-slow")

    assert agent_live(agent, utc_now())
    assert up == 1.0


async def test_a_fresh_agent_is_up(api: AsyncClient, db: AsyncSession) -> None:
    agent = make_agent(agent_name="metrics-on", heartbeat_interval=60)
    db.add(agent)
    await db.flush()

    assert await _agent_up(api, "metrics-on") == 1.0
    assert agent_live(agent, utc_now())
