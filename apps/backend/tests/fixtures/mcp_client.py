"""Call MCP tools over real HTTP, as an AI client does.

    async with mcp_client(token) as mcp:
        page = await mcp.call("create_status_page", {"name": "Ops", "slug": "ops"})

`call` answers a tool's JSON payload and fails the test on an error; `refused`
answers an error's text and fails the test on a success.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
from app.core import rate_limit
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from httpx import ASGITransport
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

from fixtures.factories import make_user

BASE_URL = "https://monitor.example.test"


class McpClient:
    """One token's calls to the mounted MCP app."""

    def __init__(self, http: httpx.AsyncClient, token: str) -> None:
        self._http = http
        self._token = token

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        response = await self._http.post(
            "/mcp/",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        body: dict[str, Any] = response.json()
        assert "result" in body, body
        result: dict[str, Any] = body["result"]
        return result

    async def tools(self) -> dict[str, dict[str, Any]]:
        """Every tool this token is shown, by name."""
        listed = (await self.rpc("tools/list", {}))["tools"]
        return {tool["name"]: tool for tool in listed}

    async def _text(
        self, tool: str, arguments: dict[str, Any], *, error: bool
    ) -> str:
        result = await self.rpc("tools/call", {"name": tool, "arguments": arguments})
        text = str(result["content"][0]["text"])
        assert result["isError"] is error, text
        return text

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        return json.loads(await self._text(tool, arguments or {}, error=False))

    async def refused(self, tool: str, arguments: dict[str, Any] | None = None) -> str:
        return await self._text(tool, arguments or {}, error=True)


@asynccontextmanager
async def mcp_client(token: str) -> AsyncIterator[McpClient]:
    """The MCP app, mounted as app.main mounts it, called with `token`."""
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    rate_limit.admin_token_calls.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    app = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url=BASE_URL, timeout=30
        ) as http,
    ):
        yield McpClient(http, token)


async def make_mcp_token(
    db: AsyncSession, role: str, scopes: list[str]
) -> tuple[UUID, str]:
    """A new user of `role` and a token of theirs with `scopes`."""
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    user_id = user.id
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user_id, ApiTokenCreate(name=f"mcp-{role}", scopes=scopes)
    )
    return user_id, plaintext
