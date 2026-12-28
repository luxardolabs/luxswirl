"""The real server in a process of its own, sending to the test's collector."""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import socket
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx


def free_port() -> int:
    """A port to serve on, below those the system hands out by itself (32768 and up):
    one of these is given to another test while the server starts."""
    while True:
        port = random.randrange(20_000, 32_000)
        with socket.socket() as probe:
            # swallowed-exceptions: taken, so another is tried.
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port


class Server:
    """One running server: its address, and what it logged."""

    def __init__(self, process: asyncio.subprocess.Process, port: int) -> None:
        self.process = process
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.lines: list[dict[str, Any]] = []
        self.raw: list[str] = []

    async def read(self) -> None:
        assert self.process.stdout is not None
        async for line in self.process.stdout:
            text = line.decode(errors="replace")
            self.raw.append(text)
            try:
                self.lines.append(json.loads(text))
            except ValueError:
                continue

    def said(self, message: str) -> list[dict[str, Any]]:
        return [line for line in self.lines if message in str(line.get("message"))]

    async def stop(self) -> float:
        """SIGTERM, as Docker sends it; the seconds the stop took."""
        began = time.monotonic()
        self.process.send_signal(signal.SIGTERM)
        await asyncio.wait_for(self.process.wait(), 30)
        return time.monotonic() - began


@asynccontextmanager
async def running(**environment: str) -> AsyncIterator[Server]:
    port = free_port()
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("OTEL_")
    }
    env |= {
        "SERVER__HOST": "127.0.0.1",
        "SERVER__PORT": str(port),
        "SERVER__ENVIRONMENT": "development",
        "ALLOWED_HOSTS": "127.0.0.1",
        "LOG_FORMAT": "json",
        "INITIAL_ADMIN_USERNAME": "admin",
        "INITIAL_ADMIN_PASSWORD": "Plain-Words-9317-Admin",
        **environment,
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.main",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        limit=2**22,
    )
    server = Server(process, port)
    reading = asyncio.create_task(server.read())
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(600):
                if process.returncode is not None:
                    raise AssertionError("".join(server.raw)[-6000:])
                try:
                    answer = await client.get(f"{server.url}/health/ready")
                    if answer.status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("".join(server.raw)[-6000:])
        yield server
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await reading
