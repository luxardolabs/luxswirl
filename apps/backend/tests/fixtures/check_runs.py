"""An agent that takes the check runs asked of it, as a server sees one."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import bcrypt
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_user

KEY = "the-agents-own-key"
CHECKS = "/api/v1/admin/checks"
_KEY_HASH = bcrypt.hashpw(KEY.encode(), bcrypt.gensalt(rounds=4)).decode()

PASSED = {
    "timestamp": "2026-12-26T12:00:00Z",
    "display_name": "x",
    "check_type": "http",
    "target": "https://example.com",
    "success": True,
    "latency_ms": 12.5,
    "http_status_code": 200,
}
FAILED = {
    **PASSED,
    "success": False,
    "error": "Expected 200, got 503",
    "http_status_code": 503,
}


async def add_agent(db: AsyncSession, **fields: Any) -> Agent:
    agent = make_agent(
        **{"api_key_hash": _KEY_HASH, "features": list(AGENT_FEATURES), **fields}
    )
    db.add(agent)
    await db.flush()
    return agent


def http_body(agent_id: UUID, **fields: Any) -> dict[str, Any]:
    return {
        "agent_id": str(agent_id),
        "display_name": "tried",
        "check_type": "http",
        "target": "https://example.com/health",
        **fields,
    }


async def token_of(
    db: AsyncSession, role: str, scopes: list[str] | None = None
) -> dict[str, str]:
    """The headers of a new user of `role`."""
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=scopes or ["*"])
    )
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def api() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        yield client
    limiter.reset()


async def claim(client: AsyncClient, agent_id: UUID, **params: Any) -> Response:
    return await client.post(
        "/api/v1/agent/check-runs/claim",
        params={"agent_id": str(agent_id), "limit": 10, **params},
        headers={"Authorization": f"Bearer {KEY}"},
    )


async def orders(client: AsyncClient, agent_id: UUID) -> list[dict[str, Any]]:
    answer = await claim(client, agent_id)
    assert answer.status_code == 200, answer.text
    runs: list[dict[str, Any]] = api_body(answer)["runs"]
    return runs


async def answer(
    client: AsyncClient, run_id: str, result: dict[str, Any], **fields: Any
) -> Response:
    return await client.post(
        f"/api/v1/agent/check-runs/{run_id}/result",
        json={"result": result, **fields},
        headers={"Authorization": f"Bearer {KEY}"},
    )
