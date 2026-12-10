"""The agent-unknown mark tells a caller nothing more about an agent's id.

An unauthenticated caller asks each agent route about a known and an unknown
agent id. The split (404 vs 401/403) is the one the dependencies answered
before the mark (they read the agent before checking its key); the mark adds
a header to the 404 and nothing else: no field naming the agent's state.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.registration_key_schema import RegistrationKeyCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.shared.agent_protocol import AGENT_UNKNOWN, REFUSAL_HEADER
from fixtures.envelope import api_body
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

P = "/api/v1/agent"


@pytest_asyncio.fixture
async def client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _known(client: AsyncClient, db: AsyncSession, approve: bool) -> UUID:
    _, registration_key = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="oracle"), created_by="tests"
    )
    resp = await client.post(
        f"{P}/register",
        json={"hostname": "oracle.test"},
        headers={"Authorization": f"Bearer {registration_key}"},
    )
    assert resp.status_code == 201, resp.text
    agent_id = UUID(api_body(resp)["agent_id"])
    if approve:
        await AgentCoreService.approve_agent(db, agent_id, actor_is_admin=True)
    return agent_id


async def _probe(client: AsyncClient, agent_id: UUID) -> dict[str, Response]:
    out: dict[str, Response] = {}
    limiter.reset()
    out["checks"] = await client.get(f"{P}/checks", params={"agent_id": str(agent_id)})
    limiter.reset()
    out["heartbeat"] = await client.post(
        f"{P}/heartbeat",
        json={
            "agent_id": str(agent_id),
            "timestamp": utc_now().isoformat(),
            "status": "online",
        },
    )
    limiter.reset()
    out["reports"] = await client.post(
        f"{P}/reports", json={"agent_id": str(agent_id), "checks": []}
    )
    return out


@pytest.mark.parametrize("approve", [True, False], ids=["approved", "pending"])
async def test_no_credentials_tells_known_from_unknown_only_by_the_status(
    client: AsyncClient, db: AsyncSession, approve: bool
) -> None:
    known = await _known(client, db, approve)
    unknown = uuid4()

    for_known = await _probe(client, known)
    for_unknown = await _probe(client, unknown)

    for route in for_known:
        k, u = for_known[route], for_unknown[route]
        assert k.status_code in (401, 403), (route, k.status_code, k.text)
        assert u.status_code == 404, (route, u.status_code, u.text)
        assert u.headers.get(REFUSAL_HEADER) == AGENT_UNKNOWN
        assert k.headers.get(REFUSAL_HEADER) != AGENT_UNKNOWN
        body = u.json()
        # Nothing about any agent beyond the id the caller sent.
        assert set(body) <= {"error", "message", "errors", "request_id", "detail"}
        assert "oracle.test" not in u.text
        assert str(known) not in u.text
