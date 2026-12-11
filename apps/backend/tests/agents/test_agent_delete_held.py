"""Deleting an agent held out (paused, disabled, rejected or archived) lets it back in.

A held agent's heartbeats are refused, and a refused heartbeat does not move
`last_seen`, so one whose process still runs reads silent. Once deleted, the
same heartbeat is answered agent-unknown and the agent registers again as
pending. So the delete confirmation of a paused, disabled, rejected or archived agent
always warns, whatever `last_seen` says, and keeps its usual button.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

AGENT_PREFIX = "/api/v1/agent"
LIVE_WARNING = "This agent is still running"
HELD_WARNING = (
    "If its process still runs, deleting it lets it register again as pending. "
    "To keep it out, leave it disabled (or rejected), or stop its container."
)


@pytest_asyncio.fixture
async def web(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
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
async def api(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _registered(api: AsyncClient, db: AsyncSession) -> tuple[UUID, str, str]:
    """A pending agent: its id, the registration key and its recovery secret."""
    _, registration_key = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="held"), created_by="tests"
    )
    resp = await api.post(
        f"{AGENT_PREFIX}/register",
        json={"hostname": "held.test"},
        headers={"Authorization": f"Bearer {registration_key}"},
    )
    assert resp.status_code == 201, resp.text
    body = api_body(resp)
    return UUID(body["agent_id"]), registration_key, body["recovery_secret"]


async def _held(api: AsyncClient, db: AsyncSession, hold: str) -> tuple[UUID, dict]:
    """An agent held out by `hold`, and the headers its running process
    heartbeats with."""
    agent_id, registration_key, secret = await _registered(api, db)
    if hold == "reject":
        await AgentCoreService.reject_agent(db, agent_id, reason="keep out")
        return agent_id, {
            "Authorization": f"Bearer {registration_key}",
            "X-Agent-Recovery-Secret": secret,
        }
    _, key = await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)
    if hold == "disable":
        await AgentCoreService.disable_agent(db, agent_id, reason="keep out")
    elif hold == "archive":
        await AgentCoreService.archive_agent(db, agent_id)
    else:
        await AgentCoreService.pause_agent(db, agent_id, reason="hold")
    return agent_id, {"Authorization": f"Bearer {key}"}


async def _beat(api: AsyncClient, agent_id: UUID, headers: dict) -> Response:
    limiter.reset()
    return await api.post(
        f"{AGENT_PREFIX}/heartbeat",
        json={
            "agent_id": str(agent_id),
            "timestamp": utc_now().isoformat(),
            "status": "online",
        },
        headers=headers,
    )


async def _seen_minutes_ago(db: AsyncSession, agent_id: UUID, minutes: int) -> None:
    agent = await db.get(Agent, agent_id)
    assert agent is not None
    agent.last_seen = utc_now() - timedelta(minutes=minutes)
    agent.heartbeat_interval = 60
    await db.flush()


HOLDS = ["disable", "pause", "reject", "archive"]


@pytest.mark.parametrize("hold", ["disable", "pause", "archive"])
async def test_a_running_paused_disabled_or_archived_agent_is_refused_and_not_seen(
    api: AsyncClient, db: AsyncSession, hold: str
) -> None:
    """Its process heartbeats, is refused, and `last_seen` does not move:
    it reads silent though it runs."""
    agent_id, headers = await _held(api, db, hold)
    await _seen_minutes_ago(db, agent_id, 10)
    before = (await db.get(Agent, agent_id)).last_seen

    beat = await _beat(api, agent_id, headers)

    assert beat.status_code in (401, 403), beat.text
    assert beat.headers.get(REFUSAL_HEADER) not in (None, AGENT_UNKNOWN)
    agent = await db.get(Agent, agent_id)
    await db.refresh(agent)
    assert agent.last_seen == before


async def test_a_running_rejected_agent_is_answered_rejected(
    api: AsyncClient, db: AsyncSession
) -> None:
    """A rejected agent's heartbeat (registration key and secret) is answered
    with its status, so it may read live or silent: the warning cannot rest
    on `last_seen` for it either."""
    agent_id, headers = await _held(api, db, "reject")

    beat = await _beat(api, agent_id, headers)

    assert beat.status_code == 200, beat.text
    assert api_body(beat)["approval_status"] == "rejected"


@pytest.mark.parametrize("hold", HOLDS)
async def test_a_deleted_running_held_agent_is_told_unknown(
    api: AsyncClient, db: AsyncSession, hold: str
) -> None:
    """Once deleted, the same running agent gets the marked 404 it registers
    again on: it comes back as pending."""
    agent_id, headers = await _held(api, db, hold)
    await db.execute(delete(Agent).where(Agent.id == agent_id))
    await db.flush()

    beat = await _beat(api, agent_id, headers)

    assert beat.status_code == 404, beat.text
    assert beat.headers.get(REFUSAL_HEADER) == AGENT_UNKNOWN


@pytest.mark.parametrize("hold", HOLDS)
async def test_a_held_agents_delete_confirmation_always_warns(
    web: AsyncClient, api: AsyncClient, db: AsyncSession, hold: str
) -> None:
    agent_id, headers = await _held(api, db, hold)
    await _seen_minutes_ago(db, agent_id, 10)
    # Refused (paused, disabled, archived) or answered (rejected): either way it runs.
    assert (await _beat(api, agent_id, headers)).status_code in (200, 401, 403)

    dialog = await web.get(f"/agents/{agent_id}/delete-impact")

    assert dialog.status_code == 200, dialog.text
    assert HELD_WARNING in " ".join(dialog.text.split())
    assert LIVE_WARNING not in dialog.text
    # The confirmation keeps its usual button: no Delete anyway, no slots.
    assert "Delete anyway" not in dialog.text
    assert 'hx-swap-oob="true"' not in dialog.text
    assert "It cannot be undone." in dialog.text


async def test_a_running_active_agent_gets_the_live_warning(
    web: AsyncClient, api: AsyncClient, db: AsyncSession
) -> None:
    agent_id, _, _ = await _registered(api, db)
    _, key = await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)
    beat = await _beat(api, agent_id, {"Authorization": f"Bearer {key}"})
    assert beat.status_code == 200, beat.text

    dialog = await web.get(f"/agents/{agent_id}/delete-impact")

    assert LIVE_WARNING in dialog.text
    assert HELD_WARNING not in " ".join(dialog.text.split())
