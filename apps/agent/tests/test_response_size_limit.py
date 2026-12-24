"""An HTTP or JSON check reads at most MAX_BODY_BYTES of an answer, counted as
decompressed, so no target can fill the agent's memory: past it, the check fails
as a response that could not be read."""

from __future__ import annotations

import asyncio
import json
import zlib
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent import http_client
from app.checks import _ssrf_http
from app.checks._ssrf_http import MAX_BODY_BYTES
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from app.shared.check_error import CheckFailureKind

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("closing")]

MB = 1 << 20


def _cfg(check_type: str, port: int, path: str = "/", **fields: Any) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": check_type,
        "check_type": check_type,
        "target": f"http://127.0.0.1:{port}{path}",
        "timeout": 60,
        "json_path": "ok",
        "expected_value": "yes",
        **fields,
    }


def _gzip(chunks: Iterator[bytes]) -> bytes:
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    return b"".join(packer.compress(chunk) for chunk in chunks) + packer.flush()


def _zeros(megabytes: int) -> Iterator[bytes]:
    return (bytes(MB) for _ in range(megabytes))


@asynccontextmanager
async def _answering(
    body: bytes, coding: str = "", location: str = ""
) -> AsyncIterator[tuple[int, list[str]]]:
    """A server on 127.0.0.1: `/` answers `body` (as a redirect to `location`,
    when given), any other path a small JSON answer."""
    asked: list[str] = []

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            path = (await r.readuntil(b"\r\n\r\n")).split()[1].decode()
            asked.append(path)
            answer, extra, status = body, "", "200 OK"
            if path != "/":
                answer = b'{"ok": "yes"}'
            else:
                if coding:
                    extra += f"Content-Encoding: {coding}\r\n"
                if location:
                    status = "302 Found"
                    extra += f"Location: {location}\r\n"
            w.write(
                f"HTTP/1.1 {status}\r\n{extra}Connection: close\r\n"
                f"Content-Length: {len(answer)}\r\n\r\n".encode()
                + answer
            )
            await w.drain()
        except ConnectionError:
            pass
        finally:
            w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1], asked


@pytest.mark.parametrize("check", [HTTPCheck, JSONCheck])
@pytest.mark.parametrize("coding", ["", "gzip", "gzip, gzip"])
async def test_an_answer_past_the_limit_fails_the_check_by_name(
    check: type[HTTPCheck | JSONCheck], coding: str
) -> None:
    body = b"".join(_zeros(MAX_BODY_BYTES // MB + 1))
    for _ in filter(None, coding.split(", ")):
        body = _gzip(iter([body]))
    async with _answering(body, coding) as (port, asked):
        result = await check(_cfg("http", port, retries=3)).run()

    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE
    assert "larger than 32 MiB" in result["error"]
    # Another attempt would read as much again.
    assert asked == ["/"]


async def test_a_packed_answer_is_never_held_unpacked_past_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The most one unpacking step gives, whatever the ratio of what arrived."""
    given: list[int] = []
    real = _ssrf_http.Inflater.feed

    def feed(self: Any, data: bytes) -> Iterator[bytes]:
        for piece in real(self, data):
            given.append(len(piece))
            yield piece

    monkeypatch.setattr(_ssrf_http.Inflater, "feed", feed)
    async with _answering(_gzip(_zeros(400)), "gzip") as (port, _):
        result = await HTTPCheck(_cfg("http", port)).run()

    assert result["success"] is False
    assert max(given) <= 64 * 1024
    assert sum(given) <= MAX_BODY_BYTES + 64 * 1024


@pytest.mark.parametrize("coding", ["", "gzip", "deflate", "raw-deflate", "gzip, gzip"])
async def test_a_large_honest_answer_is_read_whole(coding: str) -> None:
    rows = [{"id": n, "name": f"printer-{n}"} for n in range(200_000)]
    plain = json.dumps({"ok": "yes", "rows": rows, "snow": "\u2603"}).encode()
    assert 5 * MB < len(plain) < MAX_BODY_BYTES
    body, said = plain, coding
    if coding == "deflate":
        body = zlib.compress(plain)
    elif coding == "raw-deflate":
        packer = zlib.compressobj(wbits=-15)
        body, said = packer.compress(plain) + packer.flush(), "deflate"
    else:
        for _ in filter(None, coding.split(", ")):
            body = _gzip(iter([body]))
    async with _answering(body, said) as (port, _):
        read = await JSONCheck(
            _cfg("json", port, json_path="snow", expected_value="\u2603")
        ).run()
        sized = await HTTPCheck(
            _cfg("http", port, content_regex="printer-199999")
        ).run()

    assert read["success"] is True, read["error"]
    assert sized["success"] is True, sized["error"]
    answer = sized["metrics"]["response"]
    assert answer["response_size"] == len(plain)
    assert answer["headers"].get("content-encoding", "") == said
    assert answer["headers"]["content-length"] == str(len(body))


@pytest.mark.parametrize("coding", ["gzip", "deflate", "gzip, gzip, gzip, gzip, gzip"])
async def test_an_answer_that_does_not_unpack_fails_the_check(coding: str) -> None:
    async with _answering(b"not packed at all", coding) as (port, _):
        result = await HTTPCheck(_cfg("http", port)).run()

    assert result["success"] is False
    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE


async def test_a_redirect_is_followed_past_its_body() -> None:
    async with _answering(b"moved", location="/there") as (port, asked):
        result = await JSONCheck(_cfg("json", port)).run()

    assert result["success"] is True, result["error"]
    assert asked == ["/", "/there"]


async def test_a_redirects_own_body_is_held_to_the_limit() -> None:
    body = _gzip(_zeros(MAX_BODY_BYTES // MB + 1))
    async with _answering(body, "gzip", location="/there") as (port, _):
        result = await HTTPCheck(_cfg("http", port)).run()

    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE


async def test_a_connection_is_kept_for_the_next_run() -> None:
    """The answer is read to its end, so its connection serves the next check."""
    connections = 0

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        while True:
            try:
                await r.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError, ConnectionError:
                break
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\n\r\n" + b'{"ok": "yes"}')
            await w.drain()
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        for _ in range(3):
            assert (await JSONCheck(_cfg("json", port)).run())["success"] is True
        await http_client.aclose_all()

    assert connections == 1


def test_the_rebuilt_answer_needs_no_other_unpacker() -> None:
    """The agent asks only for codings it unpacks itself."""
    asked = httpx.AsyncClient().headers["accept-encoding"]

    assert set(asked.split(", ")) <= {"gzip", "deflate"}
