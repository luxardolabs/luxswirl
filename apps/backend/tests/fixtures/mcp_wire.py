"""The MCP server over real HTTP, for the tests of its tools."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
from app.core import rate_limit
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.models.user_model import User
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from httpx import ASGITransport
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

from fixtures.envelope import api_body
from fixtures.factories import make_user


class McpCaller:
    """Calls the MCP server as the holder of `token`."""

    def __init__(self, http: httpx.AsyncClient, token: str) -> None:
        self._http = http
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

    async def send(self, body: dict[str, Any]) -> httpx.Response:
        return await self._http.post("/mcp/", headers=self._headers, json=body)

    async def rpc(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = await self.send(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        )
        assert response.status_code == 200, response.text
        result: dict[str, Any] = api_body(response)["result"]
        return result

    async def tools(self) -> set[str]:
        return {tool["name"] for tool in (await self.rpc("tools/list"))["tools"]}

    async def call(self, tool: str, **arguments: Any) -> tuple[bool, str]:
        """(whether it failed, the text it answered)."""
        result = await self.rpc("tools/call", {"name": tool, "arguments": arguments})
        return result["isError"], result["content"][0]["text"]

    async def ok(self, tool: str, **arguments: Any) -> Any:
        """The JSON a call that succeeds answers."""
        failed, text = await self.call(tool, **arguments)
        assert not failed, text
        return json.loads(text)

    async def refused(self, tool: str, **arguments: Any) -> str:
        """What a call that fails answers."""
        failed, text = await self.call(tool, **arguments)
        assert failed, text
        return text


@asynccontextmanager
async def mcp_http() -> AsyncIterator[httpx.AsyncClient]:
    """The MCP app, mounted as app.main mounts it.

    Entered inside a test, not as a fixture: the session manager's task group must be
    exited in the task that entered it.
    """
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_known_tokens.reset()
    rate_limit.mcp_token_calls.reset()
    rate_limit.admin_token_calls.reset()
    rate_limit.mcp_password_resets.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    app = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as http,
    ):
        yield http


async def token_for(db: AsyncSession, user_id: UUID, scopes: list[str]) -> str:
    """A new API token of the user's, in plaintext."""
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user_id, ApiTokenCreate(name="mcp", scopes=scopes)
    )
    return plaintext


async def user_with_token(
    db: AsyncSession, role: str, scopes: list[str], **overrides: object
) -> tuple[User, str]:
    """A user of `role` and an API token of theirs, in plaintext."""
    user = make_user(role=role, **overrides)
    db.add(user)
    await db.flush()
    return user, await token_for(db, user.id, scopes)
