"""A database's answer is read within limits, as an HTTP one is: past them its check
fails by name, and the agent never holds more. The servers here speak just enough of
each protocol to answer one query."""

from __future__ import annotations

import asyncio
import contextlib
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import psutil
import pytest
from app.checks._answer_limit import MAX_ANSWER_ROWS, PostgresRows
from app.checks.mysql import MySQLCheck
from app.checks.postgres import PostgreSQLCheck
from app.shared.check_error import CheckFailureKind

pytestmark = pytest.mark.unit

_MIB = 1 << 20


def _pg(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


@asynccontextmanager
async def _postgres(row_bytes: int, rows: int) -> AsyncIterator[int]:
    ready = _pg(b"Z", b"I")
    row = _pg(b"D", struct.pack("!HI", 1, row_bytes) + b"x" * row_bytes)
    described = (
        _pg(b"1", b"")
        + _pg(b"t", struct.pack("!H", 0))
        + _pg(
            b"T",
            struct.pack("!H", 1) + b"v\0" + struct.pack("!IHIhih", 0, 0, 25, -1, -1, 0),
        )
    )

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            while True:  # start-up; SSL is declined
                (size,) = struct.unpack("!I", await r.readexactly(4))
                body = await r.readexactly(size - 4)
                if body[:4] != struct.pack("!I", 80877103):
                    break
                w.write(b"N")
            w.write(
                _pg(b"R", struct.pack("!I", 0))
                + _pg(b"S", b"server_version\x0016.0\0")
                + _pg(b"S", b"client_encoding\0UTF8\0")
                + _pg(b"K", struct.pack("!II", 1, 1))
                + ready
            )
            while True:
                kind = await r.readexactly(1)
                (size,) = struct.unpack("!I", await r.readexactly(4))
                await r.readexactly(size - 4)
                if kind == b"X":
                    break
                if kind == b"P":
                    w.write(described)
                elif kind == b"B":
                    w.write(_pg(b"2", b""))
                elif kind == b"E":
                    at_once = max(1, 65536 // len(row))
                    for at in range(0, rows, at_once):
                        w.write(row * min(at_once, rows - at))
                        await w.drain()
                    w.write(_pg(b"C", b"SELECT 1\0"))
                elif kind == b"S":
                    w.write(ready)
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


@asynccontextmanager
async def _mysql(row_bytes: int, rows: int) -> AsyncIterator[int]:
    def packet(seq: int, body: bytes) -> bytes:
        return struct.pack("<I", len(body))[:3] + bytes([seq % 256]) + body

    ok = b"\0\0\0\x02\0\0\0"
    hello = (
        b"\x0a8.0.0\0"
        + struct.pack("<I", 1)
        + b"abcdefgh\0"
        + struct.pack("<H", 0xF7FF)
        + b"\x21"
        + struct.pack("<H", 2)
        + struct.pack("<H", 0x000F)
        + b"\x15"
        + b"\0" * 10
        + b"ijklmnopqrst\0"
        + b"mysql_native_password\0"
    )
    column = (
        b"\x03def\0\0\0\x01v\0\x0c"
        + struct.pack("<HIBHB", 33, 255, 253, 0, 0)
        + b"\0\0"
    )
    row = b"\xfd" + struct.pack("<I", row_bytes)[:3] + b"x" * row_bytes

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        async def take() -> bytes:
            size = await r.readexactly(4)
            return await r.readexactly(int.from_bytes(size[:3], "little"))

        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            w.write(packet(0, hello))
            await take()
            w.write(packet(2, ok))
            while True:
                if not (await take()).endswith(b"SELECT 1"):
                    w.write(packet(1, ok))
                    continue
                eof = b"\xfe\0\0\x02\0"
                w.write(packet(1, b"\x01") + packet(2, column) + packet(3, eof))
                for n in range(rows):
                    w.write(packet(4 + n, row))
                    if n % 1000 == 0 or row_bytes > 1000:
                        await w.drain()
                w.write(packet(4 + rows, eof))
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


KINDS = {"postgres": (_postgres, PostgreSQLCheck), "mysql": (_mysql, MySQLCheck)}


async def _run(kind: str, row_bytes: int, rows: int) -> tuple[dict[str, Any], int]:
    """The check's result, and the MiB the agent grew by at the most meanwhile."""
    serving, check = KINDS[kind]
    me = psutil.Process()
    before = most = me.memory_info().rss
    async with asyncio.timeout(100), serving(row_bytes, rows) as port:
        run = asyncio.create_task(
            check(
                {
                    "check_id": str(uuid4()),
                    "name": "c",
                    "check_type": kind,
                    "target": f"{kind}://u:p@127.0.0.1:{port}/d",
                    "timeout": 60,
                }
            ).run()
        )
        while not run.done():
            most = max(most, me.memory_info().rss)
            await asyncio.sleep(0.02)
    return run.result(), (most - before) // _MIB


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("row_bytes", "rows", "limit"),
    [
        pytest.param(_MIB, 600, "16 MiB", id="large rows"),
        pytest.param(17 * _MIB - 100_000, 1, "16 MiB", id="one huge row"),
        pytest.param(1, MAX_ANSWER_ROWS + 1, "100000 rows", id="many rows"),
    ],
)
async def test_an_answer_past_a_limit_fails_the_check_by_name(
    kind: str, row_bytes: int, rows: int, limit: str
) -> None:
    if kind == "mysql" and row_bytes > 16 * _MIB:
        # One packet holds no more; the row is one byte under it, past the limit
        # with the packets before it.
        row_bytes = 0xFFFFFF - 5
    result, grew = await _run(kind, row_bytes, rows)

    assert result["success"] is False
    assert result["error"] == f"The database's answer is larger than {limit}"
    assert result["error_kind"] == CheckFailureKind.INVALID_RESPONSE
    assert grew < 200


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("row_bytes", "rows"), [(1, MAX_ANSWER_ROWS), (15 * _MIB, 1), (10, 0)]
)
async def test_an_answer_within_the_limits_is_read_whole(
    kind: str, row_bytes: int, rows: int
) -> None:
    result, _ = await _run(kind, row_bytes, rows)

    assert result["success"] is True, result.get("error")
    assert result["metrics"][kind]["row_count"] == rows


@pytest.mark.parametrize("size", [1, 3, 5, 7, 1000])
def test_rows_are_counted_however_their_bytes_are_cut(size: int) -> None:
    stream = (
        _pg(b"T", b"DDDDDDDD")
        + _pg(b"D", b"D" * 20)
        + _pg(b"D", b"")
        + _pg(b"N", b"")
        + _pg(b"D", b"\0\0")
        + _pg(b"C", b"SELECT 3\0")
    )
    rows_in = PostgresRows()

    counted = [rows_in(stream[at : at + size]) for at in range(0, len(stream), size)]

    assert sum(counted) == 3
