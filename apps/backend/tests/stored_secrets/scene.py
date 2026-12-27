"""What the stored-secret tests share: agents that may hold one, callers by role."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from app.core.config import settings
from app.main import app
from app.models.agent_model import Agent
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

SECRETS = "/api/v1/admin/secrets"
CHECKS = "/api/v1/admin/checks"
VALUE = "kT9-vQ/2+hello=wo"
DATABASE = "postgresql://db.example.test"
LOGIN = "postgresql://monitor:{{secret:db}}@db.example.test/app"


async def caller(
    db: AsyncSession, role: str = "admin", scopes: tuple[str, ...] = ("*",)
) -> AsyncClient:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=list(scopes))
    )
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"Authorization": f"Bearer {token}"},
    )


async def holder(db: AsyncSession, name: str = "edge", **fields: Any) -> Agent:
    """An approved agent that may be given a secret."""
    agent = make_agent(
        agent_name=name,
        features=list(AGENT_FEATURES),
        recovery_secret_hash=uuid4().hex,
        **fields,
    )
    db.add(agent)
    await db.flush()
    return agent


async def make_secret(
    api: AsyncClient, *agents: Agent, name: str = "db", **fields: Any
) -> Response:
    return await api.post(
        SECRETS,
        json={
            "name": name,
            "secret_value": VALUE,
            "origins": [DATABASE],
            "agent_ids": [str(agent.id) for agent in agents],
            **fields,
        },
    )


async def make_login(api: AsyncClient, agent: Agent, **fields: Any) -> Response:
    return await api.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": f"login-{uuid4().hex[:8]}",
            "check_type": "postgres",
            "target": DATABASE,
            "connection_string": LOGIN,
            **fields,
        },
    )


async def served(
    db: AsyncSession, agent: Agent, features: tuple[str, ...] = AGENT_FEATURES
) -> dict[str, Any]:
    """The one check the agent is served, as it reads it."""
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=features
    )
    (check,) = listed.model_dump(mode="json")["checks"]
    return check


async def given(db: AsyncSession, agent: Agent) -> dict[str, Any]:
    """The one secret of the one check the agent is served."""
    (secret,) = (await served(db, agent))["secrets"]
    return secret


__all__ = [
    "CHECKS",
    "DATABASE",
    "LOGIN",
    "SECRETS",
    "VALUE",
    "caller",
    "given",
    "holder",
    "make_login",
    "make_secret",
    "served",
]
