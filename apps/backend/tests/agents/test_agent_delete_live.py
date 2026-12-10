"""Deleting an agent that is still running: it registers again as pending.

The server answers a deleted agent's heartbeat that it has no such agent, and
the agent registers again. So the delete confirmation of an agent last seen
within its silence threshold (`app.core.liveness`) says so, and offers Reject
(only where Reject applies: a pending agent) beside "Delete anyway". A silent
agent's confirmation is unchanged.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.liveness import agent_live
from app.main import app
from app.models.maintenance_job_model import MaintenanceJob
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

LIVE_WARNING = "This agent is still running"


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


async def _jobs(db: AsyncSession, agent_id: UUID) -> list[MaintenanceJob]:
    result = await db.execute(
        select(MaintenanceJob).where(MaintenanceJob.target_id == agent_id)
    )
    return list(result.scalars().all())


async def test_a_live_pending_agents_confirmation_warns_and_offers_reject(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(agent_name="edge-07", approval_status="pending")
    db.add(agent)
    await db.flush()

    resp = await client.get(f"/agents/{agent.id}/delete-impact")

    assert resp.status_code == 200, resp.text
    assert LIVE_WARNING in resp.text
    assert "last seen" in resp.text
    assert "will register again as pending" in resp.text
    assert (
        "To keep it out, Reject it instead, or stop its container first." in resp.text
    )
    assert f"/agents/{agent.id}/reject-web" in resp.text
    assert "Delete anyway" in resp.text


async def test_a_live_active_agents_confirmation_warns_and_offers_disable(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Reject takes only a pending agent; an active one is kept out, row and
    all, by Disable (refused, it never registers again and runs nothing)."""
    agent = make_agent(agent_name="edge-07")
    db.add(agent)
    await db.flush()

    resp = await client.get(f"/agents/{agent.id}/delete-impact")

    assert resp.status_code == 200, resp.text
    assert LIVE_WARNING in resp.text
    assert "will register again as pending" in resp.text
    assert (
        "To keep it out, Disable it instead, or stop its container first." in resp.text
    )
    assert f"/agents/{agent.id}/disable-web" in resp.text
    assert f"/agents/{agent.id}/reject-web" not in resp.text
    assert "Delete anyway" in resp.text


async def test_a_live_pending_agent_is_not_offered_disable(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(agent_name="edge-07", approval_status="pending")
    db.add(agent)
    await db.flush()

    resp = await client.get(f"/agents/{agent.id}/delete-impact")

    assert f"/agents/{agent.id}/disable-web" not in resp.text


async def test_disable_from_the_live_warning_disables_the_agent(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(agent_name="edge-07")
    db.add(agent)
    await db.flush()
    dialog = await client.get(f"/agents/{agent.id}/delete-impact")
    disable_url = f"/agents/{agent.id}/disable-web"
    assert disable_url in dialog.text

    resp = await client.post(disable_url)

    assert resp.status_code == 200, resp.text
    await db.refresh(agent)
    assert agent.approval_status == "disabled"
    assert await _jobs(db, agent.id) == []


async def test_an_agent_with_a_long_interval_reads_live_on_the_page_and_the_warning(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Heartbeating every ten minutes, last seen seven minutes ago: within
    its silence threshold. The agents page's dot and the delete warning read
    it by the same rule (`app.core.liveness`)."""
    agent = make_agent(
        agent_name="slow-01",
        heartbeat_interval=600,
        last_seen=utc_now() - timedelta(minutes=7),
    )
    db.add(agent)
    await db.flush()

    page = await client.get("/agents")
    dialog = await client.get(f"/agents/{agent.id}/delete-impact")

    assert page.status_code == 200, page.text
    assert "slow-01" in page.text
    assert "bg-status-success animate-pulse" in page.text
    assert "bg-status-error" not in page.text
    assert LIVE_WARNING in dialog.text


async def test_an_agent_past_its_threshold_reads_silent_on_both(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(
        agent_name="slow-02",
        heartbeat_interval=60,
        last_seen=utc_now() - timedelta(minutes=10),
    )
    db.add(agent)
    await db.flush()

    page = await client.get("/agents")
    dialog = await client.get(f"/agents/{agent.id}/delete-impact")

    assert "slow-02" in page.text
    assert "bg-status-error" in page.text
    assert "bg-status-success animate-pulse" not in page.text
    assert LIVE_WARNING not in dialog.text


@pytest.mark.parametrize("approval_status", ["pending", "active"])
async def test_a_silent_agents_confirmation_is_unchanged(
    client: AsyncClient, db: AsyncSession, approval_status: str
) -> None:
    agent = make_agent(
        agent_name="edge-07",
        approval_status=approval_status,
        last_seen=utc_now() - timedelta(hours=1),
        heartbeat_interval=60,
    )
    db.add(agent)
    await db.flush()

    resp = await client.get(f"/agents/{agent.id}/delete-impact")

    assert resp.status_code == 200, resp.text
    assert "It cannot be undone." in resp.text
    assert LIVE_WARNING not in resp.text
    assert "reject-web" not in resp.text
    assert "Delete anyway" not in resp.text


async def test_the_panel_holds_the_slots_the_warning_fills(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(agent_name="edge-07", approval_status="pending")
    db.add(agent)
    await db.flush()

    panel = await client.get(f"/agents/{agent.id}/edit-form")
    dialog = await client.get(f"/agents/{agent.id}/delete-impact")

    for slot in (f"agent-delete-reject-{agent.id}", f"agent-delete-submit-{agent.id}"):
        assert f'id="{slot}"' in panel.text
        assert f'id="{slot}"' in dialog.text
    assert dialog.text.count('hx-swap-oob="true"') == 2


async def test_reject_from_the_live_warning_rejects_the_agent(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(agent_name="edge-07", approval_status="pending")
    db.add(agent)
    await db.flush()
    dialog = await client.get(f"/agents/{agent.id}/delete-impact")
    reject_url = f"/agents/{agent.id}/reject-web"
    assert reject_url in dialog.text

    resp = await client.post(reject_url)

    assert resp.status_code == 200, resp.text
    await db.refresh(agent)
    assert agent.approval_status == "rejected"
    assert await _jobs(db, agent.id) == []


async def test_delete_anyway_still_queues_the_delete(
    client: AsyncClient, db: AsyncSession
) -> None:
    agent = make_agent(agent_name="edge-07", approval_status="pending")
    db.add(agent)
    await db.flush()
    dialog = await client.get(f"/agents/{agent.id}/delete-impact")
    assert "Delete anyway" in dialog.text

    resp = await client.request(
        "DELETE", f"/agents/{agent.id}", data={"confirm_name": "edge-07"}
    )

    assert resp.status_code == 200, resp.text
    assert len(await _jobs(db, agent.id)) == 1


def test_an_agent_on_the_server_default_interval_reads_offline_after_75_seconds() -> (
    None
):
    """An agent with no interval of its own heartbeats at the server default
    (5 s): online for three intervals plus a minute, 75 s, as the user guide
    says."""
    assert settings.server.default_heartbeat_interval == 5
    now = utc_now()
    within = make_agent(heartbeat_interval=None, last_seen=now - timedelta(seconds=70))
    past = make_agent(heartbeat_interval=None, last_seen=now - timedelta(seconds=80))

    assert agent_live(within, now)
    assert not agent_live(past, now)


def test_an_agent_on_a_60_second_interval_is_online_at_two_minutes() -> None:
    now = utc_now()
    agent = make_agent(heartbeat_interval=60, last_seen=now - timedelta(minutes=2))

    assert agent_live(agent, now)
