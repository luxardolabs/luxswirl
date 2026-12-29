"""A pending agent's heartbeat when an operator acts between its checks.

Real commits (worker_db): an operator's change lands between the
dependency's recovery-secret check and process_heartbeat's locked re-check.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    RecoverySecretRefusedException,
)
from app.core.rate_limit import limiter
from app.core.security import authenticate_heartbeat
from app.main import app
from app.models.agent_model import Agent
from app.schemas.agent_schema import AgentHeartbeat, AgentHeartbeatResponse
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from fastapi import HTTPException
from fixtures.envelope import api_body
from fixtures.factories import make_agent
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def _pending_secret_beat(
    worker_db, meanwhile: str, *, ip: str
) -> tuple[AgentHeartbeatResponse | None, Agent]:
    async with worker_db() as s:
        agent, secret = await AgentCoreService.register_agent(
            s, hostname=f"r2-{meanwhile}.test"
        )
        await s.commit()
    resp: AgentHeartbeatResponse | None = None
    async with worker_db() as hb:
        row = await AgentCoreService.get_agent_by_id(hb, agent.id)
        checked_secret = row.recovery_secret_hash
        used_key = await authenticate_heartbeat(row, None, secret, ip)
        assert used_key is False
        async with worker_db() as op:
            if meanwhile in ("approve", "approve_revoke", "approve_regenerate"):
                await AgentCoreService.approve_agent(op, agent.id, actor_is_admin=True)
            if meanwhile == "approve_revoke":
                await AgentKeyCoreService.revoke_agent_key(op, agent.id)
            if meanwhile == "approve_regenerate":
                await AgentKeyCoreService.regenerate_agent_key(op, agent.id)
            if meanwhile == "reject":
                await AgentCoreService.reject_agent(op, agent.id)
            if meanwhile == "delete":
                await AgentCoreService.delete_agent(op, agent.id, actor_is_admin=True)
            await op.commit()
        resp = await AgentCoreService.process_heartbeat(
            hb,
            agent.id,
            AgentHeartbeat(
                agent_id=agent.id, timestamp=utc_now(), status="online", tags=["r2"]
            ),
            using_agent_key=False,
            verified_key_hash=None,
            verified_secret_hash=checked_secret,
        )
        await hb.commit()
    async with worker_db() as s:
        return resp, await AgentCoreService.get_agent_by_id(s, agent.id)


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()


async def test_no_change_meanwhile_applies(worker_db, auth_on) -> None:
    resp, stored = await _pending_secret_beat(worker_db, "none", ip="198.51.100.40")
    assert resp is not None and resp.agent_key_accepted is False
    assert stored.tags == ["r2"]


async def test_approve_meanwhile_writes_nothing(worker_db, auth_on) -> None:
    resp, stored = await _pending_secret_beat(worker_db, "approve", ip="198.51.100.41")
    assert resp is not None
    assert resp.agent_key_accepted is False
    assert resp.jobs == []
    assert resp.approval_status == "active"
    assert stored.tags != ["r2"]


async def test_approve_then_revoke_meanwhile_is_refused(worker_db, auth_on) -> None:
    with pytest.raises(RecoverySecretRefusedException):
        await _pending_secret_beat(worker_db, "approve_revoke", ip="198.51.100.42")


async def test_approve_then_regenerate_meanwhile_reads_status_only(
    worker_db, auth_on
) -> None:
    resp, stored = await _pending_secret_beat(
        worker_db, "approve_regenerate", ip="198.51.100.43"
    )
    assert resp is not None and resp.agent_key_accepted is False
    assert resp.jobs == []
    assert stored.tags != ["r2"]


async def test_reject_meanwhile_writes_nothing(worker_db, auth_on) -> None:
    resp, stored = await _pending_secret_beat(worker_db, "reject", ip="198.51.100.44")
    assert resp is not None and resp.approval_status == "rejected"
    assert stored.tags != ["r2"]


async def test_delete_meanwhile_is_not_found(worker_db, auth_on) -> None:
    with pytest.raises(AgentNotFoundException):
        await _pending_secret_beat(worker_db, "delete", ip="198.51.100.45")


async def test_no_secret_pending_never_reaches_core(worker_db, auth_on) -> None:
    """A pre-secrets pending row (no hash, not voided): the dependency
    refuses before core, whatever the Authorization carries."""
    async with worker_db() as s:
        agent = make_agent(approval_status="pending", hostname="r2-legacy.test")
        s.add(agent)
        await s.commit()
    async with worker_db() as hb:
        row = await AgentCoreService.get_agent_by_id(hb, agent.id)
        for auth in (None, "Bearer lsw_reg_whatever", "Bearer anything"):
            with pytest.raises(HTTPException) as e:
                await authenticate_heartbeat(row, auth, None, "198.51.100.46")
            assert e.value.status_code in (401, 429)


# auth_enabled=false: the change must neither break nor tighten it.
@pytest_asyncio.fixture
async def open_client(db: AsyncSession, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", False)
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def test_auth_off_pending_no_credentials_still_answers(
    open_client: AsyncClient, db: AsyncSession
) -> None:
    agent, _secret = await AgentCoreService.register_agent(db, hostname="r2-off.test")
    await db.commit()
    r = await open_client.post(
        "/api/v1/agent/heartbeat",
        json={
            "agent_id": str(agent.id),
            "timestamp": utc_now().isoformat(),
            "status": "online",
        },
    )
    assert r.status_code == 200, r.text
    assert api_body(r)["approval_status"] == "pending"
