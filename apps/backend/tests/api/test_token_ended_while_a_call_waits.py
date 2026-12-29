"""An API or MCP call whose token ends, or whose user is demoted or disabled, while it
waits on a row changes nothing.

The token is judged before the call runs, in a transaction of its own; the call can then
wait for seconds behind another transaction, and went on to write with the rights it was
let in with.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.agent_model import Agent
from app.models.api_token_model import ApiToken
from app.models.user_model import User
from app.services.core.auth_core_service import AuthCoreService
from fixtures.ended_sign_in import waits_for_a_lock
from fixtures.factories import make_agent, make_user
from fixtures.mcp_wire import McpCaller, mcp_http, token_for, user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ENDINGS: dict[str, dict[str, object]] = {
    "demoted": {"role": "viewer"},
    "disabled": {"is_active": False},
    "owes-a-password": {"must_change_password": True},
}
NEW = "Br4nd-New!Pass-xyz"


@pytest.fixture(autouse=True)
def signed_in_only(monkeypatch: pytest.MonkeyPatch) -> object:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


def _api(token: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _rename(surface: str, token: str, agent: UUID) -> tuple[bool, str]:
    """Rename the agent; whether that was refused, and the answer."""
    if surface == "api":
        async with _api(token) as client:
            answer = await client.patch(
                f"/api/v1/admin/agents/{agent}", json={"agent_name": "renamed"}
            )
        return answer.status_code == 401, f"{answer.status_code} {answer.text}"
    async with mcp_http() as http:
        return await McpCaller(http, token).call(
            "update_agent", agent_id=str(agent), changes={"agent_name": "renamed"}
        )


@pytest.mark.parametrize("ending", ["nothing", "revoked", "expired", *ENDINGS])
@pytest.mark.parametrize("surface", ["api", "mcp"])
async def test_a_call_that_outlives_its_token_changes_nothing(
    worker_db: Any, surface: str, ending: str
) -> None:
    async with worker_db() as s:
        user, token = await user_with_token(
            s, "admin", ["*"], username=f"adm-{uuid4().hex[:6]}"
        )
        agent = make_agent()
        s.add(agent)
        await s.commit()
        user_id, agent_id, name = user.id, agent.id, agent.agent_name

    async with worker_db() as holder:
        await holder.execute(
            select(Agent.id).where(Agent.id == agent_id).with_for_update()
        )
        call = asyncio.create_task(_rename(surface, token, agent_id))
        await waits_for_a_lock(worker_db)
        async with worker_db() as s:
            if ending in ENDINGS:
                await s.execute(
                    update(User).where(User.id == user_id).values(**ENDINGS[ending])
                )
            elif ending != "nothing":
                column = "revoked_at" if ending == "revoked" else "expires_at"
                await s.execute(
                    update(ApiToken)
                    .where(ApiToken.user_id == user_id)
                    .values({column: func.now()})
                )
            await s.commit()
        await holder.commit()
        refused, said = await call

    async with worker_db() as s:
        stored = await s.scalar(select(Agent.agent_name).where(Agent.id == agent_id))
    if ending == "nothing":
        assert (refused, stored) == (False, "renamed"), said
    else:
        assert (refused, stored) == (True, name), said
        assert "token was revoked or its user changed" in said


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/reset-password", {"new_password": NEW, "must_change": True}),
        ("PATCH", "", {"role": "viewer"}),
        ("PATCH", "", {"full_name": "Me"}),
    ],
    ids=["password", "role", "name"],
)
async def test_an_admin_changes_their_own_account_over_the_api(
    db: AsyncSession, method: str, path: str, body: dict[str, Any]
) -> None:
    """Such a change ends or alters the very token it was asked with, and is kept."""
    db.add(make_user(role="admin"))
    user, token = await user_with_token(db, "admin", ["*"])

    async with _api(token) as client:
        answer = await client.request(
            method, f"/api/v1/admin/users/{user.id}{path}", json=body
        )

    assert answer.status_code == 200, answer.text
    await db.refresh(user)
    if path:
        assert AuthCoreService.verify_password(NEW, user.password_hash)
    else:
        assert all(getattr(user, name) == value for name, value in body.items())


async def test_a_stolen_token_cannot_undo_the_owners_password_change(
    worker_db: Any,
) -> None:
    async with worker_db() as s:
        me = make_user(username=f"adm-{uuid4().hex[:6]}", role="admin")
        s.add(me)
        await s.flush()
        stolen = await token_for(s, me.id, ["*"])
        await s.commit()
        my_id = me.id
    body = {"new_password": "Th1ef-Chosen!Pass-1", "must_change": False}

    async with _api(stolen) as client, worker_db() as owner:
        await AuthCoreService().change_password(owner, my_id, "TestPass123!", NEW)
        theft = asyncio.create_task(
            client.post(f"/api/v1/admin/users/{my_id}/reset-password", json=body)
        )
        await waits_for_a_lock(worker_db)
        await owner.commit()
        answer = await theft

    async with worker_db() as s:
        stored = await s.scalar(select(User.password_hash).where(User.id == my_id))
    assert AuthCoreService.verify_password(NEW, stored)
    assert answer.status_code == 401
