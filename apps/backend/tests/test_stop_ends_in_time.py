"""Docker kills a server ten seconds after it asks it to stop. The server, run as
its image runs it, ends before that with its shutdown steps done, whatever a client
holds open."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fixtures._db_url import WORKER_DATABASE_URL

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]
HOST = "luxswirl.example.com"
STOP_SECONDS = 10


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


async def _ready(port: int) -> bool:
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return False
    writer.write(
        f"GET /health/ready HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode()
    )
    line = await reader.readline()
    writer.close()
    return b" 200 " in line


async def test_a_half_sent_request_does_not_keep_the_server_from_stopping(
    real_commits: None, tmp_path: Path
) -> None:
    port, log = _free_port(), tmp_path / "log"
    env = os.environ | {
        "DATABASE__URL": WORKER_DATABASE_URL,
        "SECURITY__FIELD_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "ALLOWED_HOSTS": HOST,
        "SERVER__PORT": str(port),
        "SERVER__CORS_ORIGINS": json.dumps([f"https://{HOST}"]),
        "SERVER__ENVIRONMENT": "production",
    }
    with log.open("wb") as out:
        server = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.main",
            cwd=ROOT,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        async with asyncio.timeout(90):
            while not await _ready(port):
                assert server.returncode is None, log.read_text()[-4000:]
                await asyncio.sleep(0.3)
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"POST /login HTTP/1.1\r\nHost: {HOST}\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n"
            "Content-Length: 1000\r\n\r\nusername=a".encode()
        )
        await writer.drain()
        await asyncio.sleep(1)

        server.send_signal(signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait(), STOP_SECONDS)
        ended = server.returncode
        writer.close()
    finally:
        if server.returncode is None:
            server.kill()
        await server.wait()
    said = log.read_text()
    assert ended is not None, said[-2000:]
    assert "Async scheduler stopped" in said
    assert "Database connections closed" in said
