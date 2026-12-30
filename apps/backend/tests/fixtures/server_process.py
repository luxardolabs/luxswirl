"""The server as its image runs it: `python -m app.main`, in a process of its own."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import BinaryIO

from app.core.config import settings

from fixtures._db_url import WORKER_DATABASE_URL

ROOT = Path(__file__).resolve().parents[2]
HOST = "luxswirl.example.com"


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


def _written(log: Path) -> BinaryIO:
    return log.open("wb")


def said(log: Path) -> str:
    return log.read_text()


@contextlib.asynccontextmanager
async def server_process(
    log: Path, **environment: str
) -> AsyncIterator[tuple[asyncio.subprocess.Process, int]]:
    """The server, ready, and its port; killed if it is still there after."""
    port = _free_port()
    env = os.environ | {
        "DATABASE__URL": WORKER_DATABASE_URL,
        "SECURITY__FIELD_ENCRYPTION_KEY": settings.security.field_encryption_key,
        "ALLOWED_HOSTS": HOST,
        "SERVER__PORT": str(port),
        "SERVER__CORS_ORIGINS": json.dumps([f"https://{HOST}"]),
        "SERVER__ENVIRONMENT": "production",
        **environment,
    }
    with _written(log) as out:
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
                assert server.returncode is None, said(log)[-4000:]
                await asyncio.sleep(0.3)
        yield server, port
    finally:
        if server.returncode is None:
            server.kill()
        await server.wait()
