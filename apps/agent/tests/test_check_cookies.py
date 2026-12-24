"""The checks share their HTTP clients, never their cookies: one a target sets is sent
on the redirects of that same run alone."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]


@pytest.fixture(autouse=True)
def test_hosts_are_local(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.getaddrinfo

    def local(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = "127.0.0.1" if str(host).endswith(".test") else host
        return real(name, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local)


@asynccontextmanager
async def _serving(
    head: Callable[[bytes], str],
) -> AsyncIterator[tuple[int, list[bytes]]]:
    """A server that answers a small JSON document under the status line and headers
    `head` gives for a request; and the requests it got."""
    asked: list[bytes] = []

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        asked.append(await r.readuntil(b"\r\n\r\n"))
        w.write(
            f"HTTP/1.1 {head(asked[-1])}\r\nConnection: close\r\n"
            'Content-Length: 12\r\n\r\n{"ok":"yes"}'.encode()
        )
        await w.drain()
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1], asked


async def _run(check: type[HTTPCheck | JSONCheck], target: str) -> dict[str, Any]:
    return await check(
        {
            "check_id": str(uuid4()),
            "name": "c",
            "check_type": "json",
            "target": target,
            "timeout": 5,
            "json_path": "ok",
            "expected_value": "yes",
        }
    ).run()


@pytest.mark.parametrize("check", [HTTPCheck, JSONCheck])
async def test_a_cookie_reaches_no_other_check_and_no_later_run(
    check: type[HTTPCheck | JSONCheck],
) -> None:
    def setting(_: bytes) -> str:
        return "200 OK\r\nSet-Cookie: a=1; Domain=corp.test"

    async with _serving(setting) as (blog, _), _serving(lambda _: "200 OK") as api:
        port, asked = api
        await _run(check, f"http://blog.corp.test:{blog}/")
        result = await _run(check, f"http://api.corp.test:{port}/")
        await _run(check, f"http://blog.corp.test:{port}/")

    assert result["success"] is True, result
    assert len(asked) == 2
    assert all(b"cookie:" not in each.lower() for each in asked)


@pytest.mark.parametrize("check", [HTTPCheck, JSONCheck])
async def test_a_redirect_that_needs_the_cookie_it_set_is_followed(
    check: type[HTTPCheck | JSONCheck],
) -> None:
    """A site that sets a cookie and sends the client back for its page."""

    def gate(request: bytes) -> str:
        if b"seen=1" in request:
            return "200 OK"
        return "302 Found\r\nLocation: /\r\nSet-Cookie: seen=1"

    async with _serving(gate) as (port, asked):
        result = await _run(check, f"http://gate.test:{port}/")

    assert result["success"] is True, result
    assert len(asked) == 2
