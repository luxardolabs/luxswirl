"""Nothing a caller sends to the server ends up whole in its log, whichever library reads
it first. The server is run as its image runs it, and what it writes is read back."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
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
# More than a socket's own buffers hold.
LARGE_FILE = "/static/js/vendor/three.module.js"


def _request(line: str, *headers: str, body: bytes = b"") -> bytes:
    head = [line, f"Host: {HOST}", *headers]
    if body:
        head.append(f"Content-Length: {len(body)}")
    return "\r\n".join([*head, "", ""]).encode("latin-1") + body


def _handshake(path: str, *headers: str) -> bytes:
    return _request(
        f"GET {path}?token={SECRET} HTTP/1.1",
        "Connection: Upgrade",
        "Upgrade: websocket",
        "Sec-WebSocket-Version: 13",
        f"Sec-WebSocket-Key: {b64encode(os.urandom(16)).decode()}",
        f"Cookie: session_id={SECRET}",
        *headers,
    )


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
        shapes[f"websocket to {path}"] = _handshake(path, guess)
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


async def test_with_traces_on_the_lines_name_their_trace_and_nothing_sent(
    worker_db: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    async with worker_db() as db:
        _, token = await user_with_token(db, "viewer", ["*:read"])
        await db.commit()
    log = tmp_path / "log"
    traces = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1",
        "OTEL_TRACES_EXPORTER": "otlp",
    }
    async with server_process(log, LOG__LEVEL="DEBUG", **traces) as (_, port):
        read = len(said(log))
        for shape, request in _bad_requests(token).items():
            if shape.startswith("mcp call"):
                await _answer(port, request)
        await asyncio.sleep(0.5)
        written = said(log)[read:]
    assert SECRET not in written
    for words in ("MCP authorization denied", "MCP library: mcp/"):
        held = [line for line in written.splitlines() if words in line]
        assert held
        assert [line for line in held if '"trace_id"' not in line] == []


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
            answer = await _answer(port, request)
            if not answer:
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
    # The library's lines are in it, held to their place.
    assert "MCP library: mcp/" in said(log)
    # No page here is a websocket, so no operator is told to install a library for one.
    assert "WebSocket library" not in said(log)
    # What else uvicorn warns of is still said.
    assert "Invalid HTTP request received." in said(log)
    assert "Unsupported upgrade request." in said(log)
    assert "MCP authorization denied" in said(log)
    assert not held, "\n".join(f"{shape}: {line}" for shape, line in held.items())
    # A form or chunk that never ends is waited for; anything else is answered.
    assert set(unanswered) <= {"bad chunk"}


def _large_files_open(pid: int) -> int:
    links = []
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        with contextlib.suppress(OSError):
            links.append(str(fd.readlink()))
    return sum(link.endswith(LARGE_FILE) for link in links)


async def _asks_and_reads_nothing(port: int, asks: int, then: bytes) -> None:
    """Ask for a large file `asks` times, read none of it, send `then`, and hang up."""
    loop = asyncio.get_running_loop()
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
        sock.setblocking(False)
        with contextlib.suppress(OSError):
            await loop.sock_connect(sock, ("127.0.0.1", port))
            for sent in (*[_request(f"GET {LARGE_FILE} HTTP/1.1")] * asks, then):
                await loop.sock_sendall(sock, sent)
                await asyncio.sleep(0.4)


async def _asks_until_it_waits(port: int, pid: int) -> int:
    """How many answers fill the socket's own buffers, so that the server waits."""
    for asks in range(1, 12):
        asking = asyncio.create_task(_asks_and_reads_nothing(port, asks, b""))
        await asyncio.sleep(0.4 * asks + 0.2)
        waits = _large_files_open(pid) > 0
        await asking
        if waits:
            return asks
    raise AssertionError("the server never waited for its reader")


async def test_a_handshake_after_an_unread_answer_leaves_nothing_open(
    real_commits: None, tmp_path: Path
) -> None:
    async with server_process(tmp_path / "log") as (server, port):
        asks = await _asks_until_it_waits(port, server.pid)
        await asyncio.gather(
            *(_asks_and_reads_nothing(port, asks, _handshake("/")) for _ in range(30))
        )
        # Each is closed as the server hears that its client is gone.
        for _ in range(100):
            if not _large_files_open(server.pid):
                break
            await asyncio.sleep(0.1)
        assert _large_files_open(server.pid) == 0
