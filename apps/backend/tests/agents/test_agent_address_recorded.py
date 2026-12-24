"""An agent that names no address is known by the one its requests come from."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()


async def _post(
    peer: str, path: str, body: dict[str, Any], headers: dict[str, str]
) -> Response:
    transport = ASGITransport(app=app, raise_app_exceptions=False, client=(peer, 40000))
    async with AsyncClient(transport=transport, base_url="https://test") as client:
        return await client.post(f"/api/v1/agent/{path}", json=body, headers=headers)


async def _address(db: AsyncSession, agent_id: UUID) -> str | None:
    return await db.scalar(select(Agent.ip_address).where(Agent.id == agent_id))


@pytest.mark.parametrize(
    ("peer", "named", "headers", "recorded"),
    [
        ("203.0.113.9", None, {}, "203.0.113.9"),
        ("2001:DB8::9", None, {}, "2001:db8::9"),
        ("203.0.113.9", "10.0.0.7", {}, "10.0.0.7"),
        # From no trusted proxy, a forwarded address is the sender's own word.
        ("203.0.113.9", None, {"X-Forwarded-For": "198.51.100.1"}, "203.0.113.9"),
        ("a-socket", None, {}, "192.0.2.50"),
    ],
)
async def test_a_heartbeat_records_where_it_came_from(
    db: AsyncSession,
    peer: str,
    named: str | None,
    headers: dict[str, str],
    recorded: str,
) -> None:
    agent = make_agent(approval_status="pending", ip_address="192.0.2.50")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    beat = {
        "agent_id": str(agent.id),
        "timestamp": datetime.now(UTC).isoformat(),
        "ip_address": named,
    }

    resp = await _post(
        peer, "heartbeat", beat, {"Authorization": f"Bearer {key}", **headers}
    )

    assert resp.status_code == 200, resp.text
    assert await _address(db, agent.id) == recorded


@pytest.mark.parametrize(
    ("named", "recorded"), [(None, "203.0.113.9"), ("10.0.0.7", "10.0.0.7")]
)
async def test_a_registration_records_where_it_came_from(
    db: AsyncSession, named: str | None, recorded: str
) -> None:
    _, key = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="addr"), created_by="tests"
    )

    resp = await _post(
        "203.0.113.9",
        "register",
        {"hostname": "h", "ip_address": named},
        {"Authorization": f"Bearer {key}"},
    )

    assert resp.status_code == 201, resp.text
    assert await _address(db, UUID(api_body(resp)["agent_id"])) == recorded
