"""A token's requests in flight are counted before their bodies are read.

A client can hold a body back for as long as it likes, up to `MCP_MAX_BODY` of it in
the server's memory, so each request holds one of its token's places from before its
body is read until it is answered, however it ends.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from app.core import rate_limit
from app.core.datetime_utils import utc_now
from app.mcp import server as mcp
from app.mcp.server import MCPAuthMiddleware
from app.models.api_token_model import ApiToken
from fixtures.mcp_wire import user_with_token
from sqlalchemy import update
from starlette.types import Message, Receive, Scope, Send

pytestmark = pytest.mark.integration


class _Held:
    """One POST to /mcp whose body the client holds back until `finish`."""

    def __init__(self, token: str) -> None:
        self.reads = 0
        self.sent: list[Message] = []
        self._more: asyncio.Queue[Message] = asyncio.Queue()
        scope: Scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "root_path": "/mcp",
            "query_string": b"",
            "headers": [
                (b"host", b"t"),
                (b"authorization", f"Bearer {token}".encode()),
            ],
            "client": ("203.0.113.7", 1),
            "server": ("t", 80),
        }
        self.task = asyncio.create_task(
            MCPAuthMiddleware(_answers)(scope, self._receive, self._send)
        )

    async def _receive(self) -> Message:
        self.reads += 1
        return await self._more.get()

    async def _send(self, message: Message) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int | None:
        return next(
            (m["status"] for m in self.sent if m["type"] == "http.response.start"), None
        )

    async def reading(self) -> None:
        async with asyncio.timeout(10):
            while not self.reads and not self.task.done():
                await asyncio.sleep(0.01)

    async def finish(self, last: Message) -> int | None:
        self._more.put_nowait(last)
        await asyncio.wait_for(self.task, 10)
        return self.status


async def _answers(scope: Scope, receive: Receive, send: Send) -> None:
    """The transport, in place of the SDK's: 200, or nothing to a client gone."""
    if (await receive())["type"] == "http.disconnect":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def _token(worker_db: Any) -> str:
    rate_limit.mcp_token_calls.reset()
    async with worker_db() as s:
        _, token = await user_with_token(s, "viewer", ["*"])
        await s.commit()
    return token


WHOLE: Message = {
    "type": "http.request",
    "body": b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}',
    "more_body": False,
}


async def test_a_request_past_the_limit_is_refused_with_its_body_unread(
    worker_db: Any,
) -> None:
    token = await _token(worker_db)
    held = [_Held(token) for _ in range(mcp.MCP_TOKEN_IN_FLIGHT)]
    for one in held:
        await one.reading()

    over = _Held(token)
    await over.reading()
    unread = over.reads == 0
    if not over.task.done():
        await over.finish(WHOLE)
    ended = [await one.finish(WHOLE) for one in held]

    assert (over.status, unread) == (429, True)
    assert json.loads(over.sent[1]["body"])["error"].startswith("Too many requests in")
    assert ended == [200] * mcp.MCP_TOKEN_IN_FLIGHT


async def test_every_way_a_request_ends_gives_its_place_back(worker_db: Any) -> None:
    """A body past the limit, a client gone, a token revoked meanwhile, a request cut
    off: none leaves its token a place short."""
    token = await _token(worker_db)
    too_large: Message = {
        "type": "http.request",
        "body": b"x" * (mcp.MCP_MAX_BODY + 1),
        "more_body": True,
    }
    held = [_Held(token) for _ in range(4)]
    for one in held:
        await one.reading()
    assert sum(mcp.in_flight.values()) == 4

    assert await held[0].finish(too_large) == 413
    assert await held[1].finish({"type": "http.disconnect"}) is None
    held[2].task.cancel()
    await asyncio.gather(held[2].task, return_exceptions=True)
    async with worker_db() as s:
        await s.execute(update(ApiToken).values(revoked_at=utc_now()))
        await s.commit()
    assert await held[3].finish(WHOLE) == 401

    assert not mcp.in_flight
