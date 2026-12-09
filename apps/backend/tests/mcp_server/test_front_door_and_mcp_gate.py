"""The front door: /mcp refuses a dead token and lists exactly the tools a
token may call, its audit rows hide every secret, a websocket to /mcp is
closed through app.main.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.core import rate_limit
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.mcp.tools import ALL_TOOLS
from app.models.api_token_model import ApiToken
from app.models.mcp_tool_call_model import MCPToolCall
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _wire() -> AsyncIterator[httpx.AsyncClient]:
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    app = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 123)),
            base_url="http://testserver",
            timeout=30,
        ) as client,
    ):
        yield client


def _rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


async def _user_token(
    db: AsyncSession, role: str, scopes: list[str], **user: Any
) -> tuple[User, str]:
    owner = make_user(role=role, **user)
    db.add(owner)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, owner.id, ApiTokenCreate(name=f"a4-{role}", scopes=scopes)
    )
    return owner, plaintext


# ── 1. Every dead token is refused; a live one is the control ────────────────


@pytest.mark.parametrize(
    "state", ["forged", "revoked", "expired", "disabled", "must_change_password"]
)
async def test_a_dead_token_is_refused_by_mcp(db: AsyncSession, state: str) -> None:
    owner, token = await _user_token(db, "admin", ["*"])
    _, live = await _user_token(db, "admin", ["*"])
    if state == "forged":
        token = "lsw_" + "A" * 43
    elif state == "revoked":
        await db.execute(
            update(ApiToken)
            .where(ApiToken.user_id == owner.id)
            .values(revoked_at=utc_now())
        )
    elif state == "expired":
        await db.execute(
            update(ApiToken)
            .where(ApiToken.user_id == owner.id)
            .values(expires_at=utc_now() - timedelta(seconds=1))
        )
    elif state == "disabled":
        owner.is_active = False
    else:
        owner.must_change_password = True
    await db.flush()

    async with _wire() as client:
        control = await client.post(
            "/mcp/", headers=_headers(live), json=_rpc("tools/list")
        )
        refused = await client.post(
            "/mcp/", headers=_headers(token), json=_rpc("tools/list")
        )
        anonymous = await client.post(
            "/mcp/",
            headers={"Content-Type": "application/json"},
            json=_rpc("tools/list"),
        )

    assert control.status_code == 200, control.text
    assert refused.status_code == 401, (state, refused.text)
    assert anonymous.status_code == 401


# ── 2. tools/list shows exactly what the token may call ──────────────────────


PRINCIPALS = [
    ("viewer", ["*"]),
    ("editor", ["*:read"]),
    ("editor", ["jobs:write", "jobs:read"]),
    ("admin", ["checks:read", "alerts:write"]),
    ("admin", ["*"]),
]


@pytest.mark.parametrize(("role", "scopes"), PRINCIPALS)
async def test_listed_tools_are_exactly_the_callable_ones(
    db: AsyncSession, role: str, scopes: list[str]
) -> None:
    _, token = await _user_token(db, role, scopes)
    async with _wire() as client:
        listed_resp = await client.post(
            "/mcp/", headers=_headers(token), json=_rpc("tools/list")
        )
        listed = {t["name"] for t in api_body(listed_resp)["result"]["tools"]}
        callable_: set[str] = set()
        for tool in ALL_TOOLS:
            resp = await client.post(
                "/mcp/",
                headers=_headers(token),
                json=_rpc("tools/call", {"name": tool.name, "arguments": {}}),
            )
            result = api_body(resp)["result"]
            text = result["content"][0]["text"]
            if not text.startswith("FORBIDDEN"):
                callable_.add(tool.name)
        who = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_rpc("tools/call", {"name": "whoami", "arguments": {}}),
        )
        whoami_tools = set(
            json.loads(api_body(who)["result"]["content"][0]["text"])["tools"]
        )

    assert "whoami" in listed  # control: the meta tool is always listed
    assert listed == callable_, (role, scopes, listed ^ callable_)
    assert whoami_tools == listed - {"whoami"}


# ── 3. An audit row keeps no secret, whatever its JSON type ──────────────────


async def test_an_audit_row_keeps_no_secret_number(db: AsyncSession) -> None:
    _, token = await _user_token(db, "viewer", ["*:read"])
    arguments = {
        "check_id": str(uuid4()),
        "password": "s3cretstring",
        "api_key": 4815162342,
        "config": {"secret": [9081726354]},
    }
    async with _wire() as client:
        resp = await client.post(
            "/mcp/",
            headers=_headers(token),
            json=_rpc("tools/call", {"name": "get_check", "arguments": arguments}),
        )
    assert resp.status_code == 200, resp.text

    db.expire_all()
    rows = list(
        (
            await db.scalars(
                select(MCPToolCall).where(MCPToolCall.tool_name == "get_check")
            )
        ).all()
    )
    assert len(rows) == 1
    kept = json.dumps(rows[0].arguments)
    # Control: a string secret is masked.
    assert "s3cretstring" not in kept
    # A numeric secret under a secret-naming key is a secret all the same.
    assert "4815162342" not in kept, kept
    assert "9081726354" not in kept, kept


# ── 4. A websocket to /mcp through app.main is closed, not crashed on ────────


@pytest.mark.parametrize("path", ["/mcp/", "/mcp"])
async def test_a_websocket_to_mcp_through_the_real_app_is_closed(path: str) -> None:
    from app.main import app

    host = settings.allowed_hosts[0].lstrip("*.") or "localhost"
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", host.encode())],
        "scheme": "ws",
        "server": (host, 80),
        "client": ("10.0.0.9", 5555),
        "subprotocols": [],
    }
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "websocket.connect"}
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)

    assert sent, "nothing answered the handshake"
    assert sent[0]["type"] == "websocket.close", sent
    assert not any(m["type"] == "websocket.accept" for m in sent), sent
