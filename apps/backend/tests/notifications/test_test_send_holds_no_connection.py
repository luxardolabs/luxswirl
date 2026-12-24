"""A provider's test send waits on the endpoint with no database connection
held, by the web, the admin API and MCP, so an endpoint that never answers takes
nothing from anyone else's requests, the sender's own token included."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.db import get_engine
from app.main import app
from app.services.core.auth_core_service import AuthCoreService
from fixtures.factories import make_notification_provider, make_user
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outbox_hooks import WebhookHooks
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

pytestmark = pytest.mark.integration

PROVIDERS = "/api/v1/admin/notification-providers"
SLOW = "http://127.0.0.1/slow"


@asynccontextmanager
async def _signed_in(
    worker_db: Any, role: str
) -> AsyncIterator[tuple[AsyncClient, str]]:
    """A client with that role's web session, and an API token of the role."""
    limiter.reset()
    async with worker_db() as s:
        user = make_user(role=role)
        s.add(user)
        await s.flush()
        _, session = await AuthCoreService().create_session(s, user.id)
        _, token = await make_mcp_token(s, role, ["*"])
        await s.commit()
    host = f"https://{settings.allowed_hosts[0]}"
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=host,
        headers={"Origin": host},
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c, token
    limiter.reset()


async def _slow_provider(worker_db: Any) -> UUID:
    provider = make_notification_provider(config={"post_url": SLOW})
    provider_id: UUID = provider.id
    async with worker_db() as s:
        s.add(provider)
        await s.commit()
    return provider_id


async def _idle_in_transaction(worker_db: Any) -> int:
    async with worker_db() as s:
        return int(
            await s.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE state ="
                    " 'idle in transaction' AND datname = current_database()"
                )
            )
        )


@pytest.mark.parametrize("path", ["web", "api", "mcp"])
async def test_a_waiting_test_send_holds_no_connection(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    hook = WebhookHooks(slow={SLOW}, delay=2.0)
    hook.install(monkeypatch)
    provider_id = await _slow_provider(worker_db)
    pool: Any = get_engine().pool
    async with (
        _signed_in(worker_db, "editor") as (client, token),
        mcp_client(token) as mcp,
    ):
        bearer = {"Authorization": f"Bearer {token}"}

        def send() -> Any:
            if path == "web":
                return client.post(f"/notification-providers/{provider_id}/test")
            if path == "api":
                return client.post(f"{PROVIDERS}/{provider_id}/test", headers=bearer)
            return mcp.call(
                "test_notification_provider", {"provider_id": str(provider_id)}
            )

        assert pool.checkedout() == 0
        calls = [asyncio.create_task(send()) for _ in range(4)]
        await hook.entered.wait()
        await asyncio.sleep(0.8)
        held, idle = pool.checkedout(), await _idle_in_transaction(worker_db)
        answers = await asyncio.gather(*calls)

    assert (held, idle) == (0, 0)
    assert "TimeoutError" in str(
        [
            getattr(a, "headers", a) if path == "web" else getattr(a, "text", a)
            for a in answers
        ]
    )


async def test_a_token_works_while_its_test_send_waits(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook = WebhookHooks(slow={SLOW}, delay=7.0)
    hook.install(monkeypatch)
    provider_id = await _slow_provider(worker_db)
    async with _signed_in(worker_db, "editor") as (client, token):
        bearer = {"Authorization": f"Bearer {token}"}
        sending = asyncio.create_task(
            client.post(f"{PROVIDERS}/{provider_id}/test", headers=bearer)
        )
        await hook.entered.wait()
        during = await client.get("/api/v1/admin/me", headers=bearer)
        await sending

    assert during.status_code == 200, during.text


async def test_only_an_editor_sends_a_test(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook = WebhookHooks()
    hook.install(monkeypatch)
    provider_id = await _slow_provider(worker_db)
    web = f"/notification-providers/{provider_id}/test"
    async with _signed_in(worker_db, "viewer") as (client, token):
        refused = await client.post(web)
        api = await client.post(
            f"{PROVIDERS}/{provider_id}/test",
            headers={"Authorization": f"Bearer {token}"},
        )
        client.cookies.clear()
        anonymous = await client.post(web)

    assert (refused.status_code, api.status_code, anonymous.status_code) == (
        307,
        403,
        307,
    )
    assert "editor_required" in refused.headers["location"]
    assert "/login" in anonymous.headers["location"]
    assert hook.sent == []
