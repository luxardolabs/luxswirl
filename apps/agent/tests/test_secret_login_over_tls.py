"""MySQL over verified TLS, end to end."""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from app.checks import _ssrf_policy
from app.checks._secret_login import _verifying
from app.checks.mysql import MySQLCheck
from test_mysql_tls import BASE_CAPABILITIES, CLIENT_SSL, _handshake
from test_secret_results_and_cache import _ca_and_server, _config, _executor


@pytest.fixture(autouse=True)
def _own_trust() -> Iterator[None]:
    """The context a login is verified with is kept for the process: none of another
    test's authorities is trusted here, nor one of these afterwards."""
    _verifying.cache_clear()
    yield
    _verifying.cache_clear()


@pytest.fixture(autouse=True)
def _default_policy() -> None:
    _ssrf_policy.apply_server_policy({"block_private_networks": False})


@pytest.mark.parametrize(
    ("trusted", "san", "sent"),
    [
        (True, "127.0.0.1", True),
        (False, "127.0.0.1", False),
        (True, "127.0.0.9", False),
    ],
    ids=["control-verified", "unknown-ca", "wrong-name"],
)
async def test_mysql_sends_the_password_only_to_a_server_that_proves_itself(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, trusted: bool, san: str, sent: bool
) -> None:
    ca, ctx = _ca_and_server(tmp_path, san)
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    heard = bytearray()
    password = "pa55/w@rd:long"

    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            hello = _handshake(BASE_CAPABILITIES | CLIENT_SSL)
            body = hello[4:].replace(b"mysql_native_password", b"mysql_clear_password")
            w.write(struct.pack("<I", len(body))[:3] + b"\0" + body)
            await w.drain()
            heard.extend(await r.readexactly(36))
            await w.start_tls(ctx)
            heard.extend(await asyncio.wait_for(r.read(4096), 2))
            said = f"no login for {password}".encode()
            body = b"\xff" + struct.pack("<H", 1105) + b"#HY000" + said
            w.write(struct.pack("<I", len(body))[:3] + b"\x03" + body)
            await w.drain()
        w.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await _executor(queue).run_check(
        MySQLCheck(
            _config(
                "mysql",
                f"mysql://u:{{{{secret:db}}}}@127.0.0.1:{port}/app",
                f"mysql://127.0.0.1:{port}",
                password,
            )
        )
    )
    server.close()
    result = queue.get_nowait()
    assert (password.encode() in heard) is sent, (bytes(heard), result)
    assert password not in json.dumps(result), result
