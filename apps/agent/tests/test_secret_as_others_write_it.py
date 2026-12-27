"""The ways writers of URLs, JSON and HTML, and the MySQL driver, quote a value."""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any
from uuid import uuid4

import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks._secrets import GivenSecrets
from app.checks.mysql import MySQLCheck
from app.shared.secret_mask import SecretMask
from test_mysql_tls import _handshake


@pytest.mark.parametrize(
    ("value", "written"),
    [
        pytest.param("S3cret-word+1x", "p=S3cret-word%2B1x", id="control-url"),
        pytest.param("S3cret!word+1x", "p=S3cret!word%2B1x", id="encodeURIComponent"),
        pytest.param("pa-ss/word1", '"pa-ss\\/word1"', id="control-json"),
        pytest.param("pa&ss<word1", '"pa\\u0026ss\\u003cword1"', id="go-json"),
        pytest.param("pa&ss-word1", "<b>pa&amp;ss-word1</b>", id="control-html"),
        pytest.param('pa"ss&word1', '<b>pa"ss&amp;word1</b>', id="html-text-node"),
        pytest.param('pa"ss+word1', '"pa\\u0022ss\\u002Bword1"', id="dotnet-json"),
        pytest.param("pa's+s-word1", "<b>pa&#39;s&#43;s-word1</b>", id="go-template"),
        pytest.param("pa's-word1", "<b>pa&#039;s-word1</b>", id="php-html"),
        pytest.param("pa~ss word1", "p=pa%7Ess+word1", id="java-url"),
    ],
)
def test_a_form_the_docs_name_is_masked(value: str, written: str) -> None:
    assert "***" in SecretMask([value]).text(written)


async def _try_mysql(value: str) -> dict[str, Any]:
    """A check of a server that refuses the login and quotes the password."""

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.write(_handshake(0x1 | 0x8 | 0x200 | 0x8000 | 0x80000))
        await w.drain()
        head = await r.readexactly(4)
        await r.readexactly(int.from_bytes(head[:3], "little"))
        said = f"bad password \"{value}\" for user 'monitor'".encode()
        body = b"\xff" + struct.pack("<H", 1644) + b"#45000" + said
        w.write(len(body).to_bytes(3, "little") + bytes([head[3] + 1]) + body)
        await w.drain()
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    check = MySQLCheck(
        {
            "check_id": str(uuid4()),
            "name": "login",
            "check_type": "mysql",
            "target": "the database",
            "connection_string": f"mysql://monitor:{{{{secret:db}}}}@127.0.0.1:{port}/app?ssl=false",
            "timeout": 5,
            "secrets": GivenSecrets(
                [
                    {
                        "name": "db",
                        "value": value,
                        "origins": [f"mysql://127.0.0.1:{port}"],
                        "allow_unverified_tls": True,
                    }
                ]
            ),
        }
    )
    executor = CheckExecutor(
        {"agent_id": "a"}, {}, {}, CheckSlots(1), asyncio.Queue(), {}, "r"
    )
    async with server:
        return await executor.try_once(check, CheckSlots(1))


@pytest.mark.parametrize(
    "value", ["its-a-pass-9", "it's-a-pass-9"], ids=["control", "quote"]
)
async def test_a_mysql_error_that_quotes_the_password_is_masked(value: str) -> None:
    result = await _try_mysql(value)
    assert "bad password" in result["error"], result
    assert "s-a-pass-9" not in json.dumps(result), result["error"]
