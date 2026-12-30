"""Nothing a caller sends to the server ends up whole in its log, whichever library reads
it first. The server is run as its image runs it, and what it writes is read back."""

from __future__ import annotations

import asyncio
import json
import os
from base64 import b64encode
from pathlib import Path

import pytest
from fixtures.mcp_wire import user_with_token
from fixtures.server_process import HOST, said, server_process
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

# Shaped like no credential the redactor knows.
SECRET = "Plantedvalue4815"
UNKNOWN_AGENT = "00000000-0000-4000-8000-000000000001"
# No line is longer, whatever was sent.
LINE_BOUND = 8_000


def _request(line: str, *headers: str, body: bytes = b"") -> bytes:
    head = [line, f"Host: {HOST}", *headers]
    if body:
        head.append(f"Content-Length: {len(body)}")
    return "\r\n".join([*head, "", ""]).encode("latin-1") + body


async def _answer(port: int, request: bytes) -> bytes:
    """The start of what the server answers, read until it closes or falls silent."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=2**20)
    writer.write(request)
    read = b""
    try:
        async with asyncio.timeout(3):
            while chunk := await reader.read(65536):
                read += chunk
                if b"\r\n\r\n" in read:
                    break
    except TimeoutError, ConnectionError:
        pass
    writer.close()
    return read


def _bad_requests(token: str) -> dict[str, bytes]:
    """Every shape of bad request, to each surface, each with the planted value in it."""
    as_json = "Content-Type: application/json"
    bearer = f"Authorization: Bearer {token}"
    guess = f"Authorization: Bearer {SECRET}"
    accepts = "Accept: application/json, text/event-stream"
    form = "Content-Type: application/x-www-form-urlencoded"
    parts = "Content-Type: multipart/form-data; boundary=b"
    long = SECRET * 2_000
    shapes = {
        "not http": f"{SECRET} \x01 {SECRET}\r\n\r\n".encode(),
        "no such method": _request(f"{SECRET.upper()} / HTTP/1.1"),
        "bad header": _request("GET / HTTP/1.1", f"X {SECRET}: \x01{SECRET}"),
        "bad length": _request("POST /login HTTP/1.1", f"Content-Length: {SECRET}"),
        "bad chunk": _request("POST /login HTTP/1.1", "Transfer-Encoding: chunked")
        + f"{SECRET}\r\n".encode(),
        "bad host": f"GET / HTTP/1.1\r\nHost: {long}.example\r\n\r\n".encode(),
        "bad form": _request(
            "POST /login HTTP/1.1", form, body=f"%zz{SECRET}=%ff{SECRET}&;=".encode()
        ),
        "bad multipart": _request(
            "POST /login HTTP/1.1",
            parts,
            body=f"--b\r\n{SECRET} {SECRET}\r\n\r\n{SECRET}--b".encode(),
        ),
        "cookie": _request("GET /dashboard HTTP/1.1", f"Cookie: session_id={SECRET}"),
        "upgrade": _request(
            "GET / HTTP/1.1", "Connection: Upgrade", f"Upgrade: {SECRET}"
        ),
    }
    for path in ("/mcp/", "/", "/api/v1/agent/checks"):
        shapes[f"websocket to {path}"] = _request(
            f"GET {path}?token={SECRET} HTTP/1.1",
            "Connection: Upgrade",
            "Upgrade: websocket",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Key: {b64encode(os.urandom(16)).decode()}",
            f"Cookie: session_id={SECRET}",
            guess,
        )
    bodies = {
        "not json": f'{{"a": {SECRET}'.encode(),
        "wrong type": json.dumps([SECRET]).encode(),
        "wrong fields": json.dumps(
            {SECRET: SECRET, "name": [SECRET], "timestamp": SECRET, "results": SECRET}
        ).encode(),
        "surrogate": json.dumps({"name": f"\ud800{SECRET}"}).encode(),
        "deep": b"[" * 50_000 + SECRET.encode(),
        "long": json.dumps({"name": long, "username": long}).encode(),
    }
    for surface, line, auth in (
        ("mcp", "POST /mcp/ HTTP/1.1", bearer),
        ("mcp, no token", "POST /mcp/ HTTP/1.1", guess),
        ("admin", "POST /api/v1/admin/checks HTTP/1.1", bearer),
        ("admin, no token", "POST /api/v1/admin/checks HTTP/1.1", guess),
        ("register", "POST /api/v1/agent/register HTTP/1.1", guess),
        ("report", "POST /api/v1/agent/reports HTTP/1.1", guess),
        ("heartbeat", "POST /api/v1/agent/heartbeat HTTP/1.1", guess),
        ("ping", f"POST /api/v1/ping/{SECRET} HTTP/1.1", guess),
    ):
        for shape, body in bodies.items():
            shapes[f"{surface}: {shape}"] = _request(
                line, as_json, accepts, auth, body=body
            )
    for path in ("api/v1/admin", "api/v1/agent", "api/v1/admin/checks", "mcp", "x"):
        shapes[f"path under {path}"] = _request(
            f"GET /{path}/{SECRET}%00%ff?{SECRET}={long} HTTP/1.1", bearer
        )
    for name, value in (("page", SECRET), ("agent_id", SECRET), ("search", "%00")):
        shapes[f"query {name}"] = _request(
            f"GET /api/v1/admin/checks?{name}={value}&x={SECRET} HTTP/1.1", bearer
        )
    shapes["unknown agent"] = _request(
        f"GET /api/v1/agent/checks?agent_id={UNKNOWN_AGENT}&x={SECRET} HTTP/1.1", guess
    )
    for shape, message in {
        "no id": {"method": "tools/call", "params": {"name": SECRET}},
        "unknown tool": {"id": 1, "method": "tools/call", "params": {"name": SECRET}},
        "list arguments": {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "whoami", "arguments": [SECRET]},
        },
        "unknown argument": {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "whoami", "arguments": {SECRET: SECRET}},
        },
    }.items():
        shapes[f"mcp call: {shape}"] = _request(
            "POST /mcp/ HTTP/1.1",
            as_json,
            accepts,
            bearer,
            body=json.dumps({"jsonrpc": "2.0", **message}).encode(),
        )
    return shapes


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_no_line_holds_what_a_bad_request_sent(
    worker_db: async_sessionmaker[AsyncSession], tmp_path: Path, level: str
) -> None:
    async with worker_db() as db:
        _, token = await user_with_token(db, "editor", ["*"])
        await db.commit()
    log = tmp_path / "log"
    held: dict[str, str] = {}
    # The refused Host is named, so that an operator can see what to serve.
    named = "trusted-host refused Host "
    async with server_process(log, LOG_LEVEL=level) as (server, port):
        read = len(said(log))
        unanswered = []
        for shape, request in _bad_requests(token).items():
            if not await _answer(port, request):
                unanswered.append(shape)
            await asyncio.sleep(0.05)
            written = said(log)
            for line in written[read:].splitlines():
                planted = SECRET.lower() in line.lower() and named not in line
                if planted or len(line) > LINE_BOUND:
                    held[shape] = line[:600]
            read = len(written)
        # The server is still well, and its log is being read.
        assert b" 200 " in await _answer(port, _request("GET /health/ready HTTP/1.1"))
        assert server.returncode is None
    assert "MCP authorization denied" in said(log)
    assert not held, "\n".join(f"{shape}: {line}" for shape, line in held.items())
    # A form or chunk that never ends is waited for; anything else is answered.
    assert set(unanswered) <= {"bad chunk"}
