"""An agent's request beside a long delete of that agent, or of its checks, is answered
busy inside its own wait: a 503, which the agent sends again, never the statement
timeout's 500 and nothing the agent takes for a final refusal."""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.db.database import AsyncSessionLocal, engine
from app.main import app
from app.models.agent_model import Agent
from app.models.check_result_model import CheckResult
from app.services.core.agent_core_service import AgentCoreService
from fixtures.factories import make_check
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration

# Less than the 5 s after which PostgreSQL cancels a request's statement.
BOUND = 4.8
# A heartbeat's own lock is what it waits for, to the end of that statement timeout.
HEARTBEAT_BOUND = 8.0


async def _agent(worker_db: Any) -> tuple[UUID, str, UUID]:
    async with worker_db() as s:
        agent, _ = await AgentCoreService.register_agent(s, hostname="busy.test")
        await s.commit()
    async with worker_db() as s:
        _, key = await AgentCoreService.approve_agent(s, agent.id, actor_is_admin=True)
        check = make_check(agent_id=agent.id)
        s.add(check)
        await s.commit()
        return agent.id, key, check.id


@asynccontextmanager
async def _deleting(worker_db: Any, agent_id: UUID, held: str) -> AsyncIterator[None]:
    """What an agent delete holds while its cascade runs: its checks, then its row."""
    async with worker_db() as s:
        await s.execute(text("SET LOCAL statement_timeout = 0"))
        if held == "checks":
            await CheckCRUD.lock_for_delete(s, agent_id=agent_id)
        else:
            await AgentCRUD.lock(s, agent_id)
        yield
        await s.rollback()


@pytest.fixture
def _as_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()


async def _send(key: str, method: str, path: str, **kw: Any) -> tuple[Response, float]:
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {key}"},
    ) as client:
        began = time.monotonic()
        answer = await asyncio.wait_for(
            client.request(method, f"/api/v1/agent{path}", **kw), 30
        )
        return answer, time.monotonic() - began


def _report(agent_id: UUID, check_id: UUID) -> dict[str, Any]:
    now = utc_now().isoformat()
    return {
        "agent_id": str(agent_id),
        "timestamp": now,
        "checks": [
            {
                "check_id": str(check_id),
                "result_id": str(uuid4()),
                "display_name": "probe",
                "check_type": "ping",
                "target": "127.0.0.1",
                "timestamp": now,
                "success": True,
                "latency_ms": 5.0,
            }
        ],
    }


async def _stored(worker_db: Any) -> int:
    async with worker_db() as s:
        return int(await s.scalar(select(func.count()).select_from(CheckResult)) or 0)


@pytest.mark.parametrize("held", ["checks", "agent"])
async def test_a_report_beside_a_long_delete_is_answered_busy_then_taken(
    worker_db: Any, _as_deployed: None, held: str
) -> None:
    agent_id, key, check_id = await _agent(worker_db)
    report = _report(agent_id, check_id)

    async with _deleting(worker_db, agent_id, held):
        busy, took = await _send(key, "POST", "/reports", json=report)
    meanwhile = await _stored(worker_db)
    after, _ = await _send(key, "POST", "/reports", json=report)

    assert busy.status_code == 503, busy.text
    assert busy.json()["error"] == "AGENT_BUSY"
    assert busy.headers["Retry-After"] == "1"
    assert took < BOUND
    assert meanwhile == 0
    assert after.status_code < 300, after.text
    assert await _stored(worker_db) == 1


async def test_its_checks_are_fetched_later_too(
    worker_db: Any, _as_deployed: None
) -> None:
    agent_id, key, _ = await _agent(worker_db)
    path = f"/checks?agent_id={agent_id}"

    async with _deleting(worker_db, agent_id, "agent"):
        busy, took = await _send(key, "GET", path)
    after, _ = await _send(key, "GET", path)

    assert busy.status_code == 503, busy.text
    assert took < BOUND
    assert after.status_code == 200


async def _used(worker_db: Any, agent_id: UUID) -> datetime | None:
    async with worker_db() as s:
        used: datetime | None = await s.scalar(
            select(Agent.api_key_last_used).where(Agent.id == agent_id)
        )
        return used


async def test_a_heartbeat_is_answered_busy_then_taken(
    worker_db: Any, _as_deployed: None
) -> None:
    agent_id, key, _ = await _agent(worker_db)
    beat = {
        "agent_id": str(agent_id),
        "timestamp": utc_now().isoformat(),
        "agent_run_id": str(uuid4()),
        "hostname": "busy.test",
        "status": "online",
        "uptime_seconds": 5,
    }

    async with _deleting(worker_db, agent_id, "agent"):
        busy, took = await _send(key, "POST", "/heartbeat", json=beat)
    after, _ = await _send(key, "POST", "/heartbeat", json=beat)

    assert busy.status_code == 503, busy.text
    assert busy.json()["error"] == "AGENT_BUSY"
    assert took < HEARTBEAT_BOUND
    assert after.status_code == 200, after.text
    assert await _used(worker_db, agent_id) is not None


async def test_an_artifact_is_answered_busy_then_kept(
    worker_db: Any, _as_deployed: None
) -> None:
    agent_id, key, check_id = await _agent(worker_db)
    artifact = {
        "agent_id": str(agent_id),
        "check_id": str(check_id),
        "check_result_id": str(uuid4()),
        "check_result_timestamp": utc_now().isoformat(),
        "artifact_type": "screenshot",
        "content_type": "image/png",
        "filename": "a.png",
        "data_base64": base64.b64encode(b"\x89PNG\r\n\x1a\nxx").decode(),
    }

    async with _deleting(worker_db, agent_id, "agent"):
        busy, took = await _send(key, "POST", "/artifacts", json=artifact)
    after, _ = await _send(key, "POST", "/artifacts", json=artifact)

    assert busy.status_code == 503, busy.text
    assert took < BOUND
    assert after.status_code == 201, after.text
    assert await _used(worker_db, agent_id) is not None


async def test_an_ask_for_runs_waits_for_nobody_when_none_waits(
    worker_db: Any, _as_deployed: None
) -> None:
    agent_id, key, _ = await _agent(worker_db)
    path = f"/check-runs/claim?agent_id={agent_id}&limit=1&wait=0"

    async with _deleting(worker_db, agent_id, "agent"):
        beside, took = await _send(key, "POST", path)
    unused = await _used(worker_db, agent_id)
    after, _ = await _send(key, "POST", path)

    assert beside.status_code == 200, beside.text
    assert took < BOUND
    assert unused is None
    assert after.status_code == 200
    assert await _used(worker_db, agent_id) is not None


@asynccontextmanager
async def _pool_of(size: int) -> AsyncIterator[None]:
    """The app's sessions on a pool that holds `size` connections and no more."""
    small = create_async_engine(
        engine.url,
        pool_size=size,
        max_overflow=0,
        pool_timeout=20,
        # The app's own, which bounds a request's wait for a lock.
        connect_args={"server_settings": {"statement_timeout": "5000"}},
    )
    usual = AsyncSessionLocal.kw["bind"]
    AsyncSessionLocal.configure(bind=small)
    try:
        yield
    finally:
        AsyncSessionLocal.configure(bind=usual)
        await small.dispose()


async def test_agents_requests_beside_a_delete_leave_a_full_pool_working(
    worker_db: Any, _as_deployed: None
) -> None:
    """Each request holds one connection and never waits for a second, so those that wait
    for the deleted agent end busy, and another agent's then have their turn."""
    leaving, key, check_id = await _agent(worker_db)
    staying, its_key, its_check = await _agent(worker_db)
    beat = {
        "agent_id": str(staying),
        "timestamp": utc_now().isoformat(),
        "agent_run_id": str(uuid4()),
        "hostname": "busy.test",
        "status": "online",
        "uptime_seconds": 5,
    }

    async with _deleting(worker_db, leaving, "agent"), _pool_of(2):
        waiting = [
            asyncio.create_task(
                _send(key, "POST", "/reports", json=_report(leaving, check_id))
            )
            for _ in range(4)
        ]
        await asyncio.sleep(0.3)
        others = await asyncio.gather(
            *(
                _send(its_key, "POST", "/reports", json=_report(staying, its_check))
                for _ in range(4)
            ),
            *(_send(its_key, "POST", "/heartbeat", json=beat) for _ in range(2)),
            *(_send(its_key, "GET", f"/checks?agent_id={staying}") for _ in range(2)),
        )
        held = await asyncio.gather(*waiting)

    assert [answer.status_code for answer, _ in held] == [503] * 4
    assert {answer.status_code for answer, _ in others} <= {200, 202}
    assert await _stored(worker_db) == 4
