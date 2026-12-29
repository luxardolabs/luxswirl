"""Mail servers and mail clients for tests: a real SMTP server on a local port,
and a stand-in for the SMTP client library's conversation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from ssl import SSLContext
from typing import Any

import aiosmtplib
import pytest


@asynccontextmanager
async def listening(
    handle: Any, ssl: SSLContext | None = None, host: str = "127.0.0.1"
) -> AsyncIterator[int]:
    """A TCP server on a free port of `host`, over TLS with `ssl`, each connection given to
    `handle`."""
    # The limit holds the longest message a test sends.
    server = await asyncio.start_server(
        handle, host, 0, limit=1 << 20, ssl=ssl
    )
    async with server:
        yield server.sockets[0].getsockname()[1]


class MailServer:
    """A plain SMTP server that refuses the recipients naming `refused`, and
    drops the connection (or, with `holds`, never answers) at the step
    `drops_at`: a command (`EHLO`, `RCPT`, ...), `message` once it holds the
    whole message, or `answered` once it has said `answer` to it."""

    def __init__(
        self,
        refused: str = "",
        drops_at: str | None = None,
        holds: bool = False,
        answer: bytes = b"250 ok\r\n",
    ) -> None:
        self.answer = answer
        self.holds = holds
        self.refused = refused
        self.drops_at = drops_at
        self.senders: list[str] = []
        self.accepted: list[str] = []
        self.messages: list[str] = []

    async def __call__(
        self, r: asyncio.StreamReader, w: asyncio.StreamWriter, greets: bool = True
    ) -> None:
        if greets:
            w.write(b"220 test\r\n")
        while line := (await r.readline()).decode():
            verb = line[:4].upper()
            if verb == self.drops_at:
                break
            answer = b"250 ok\r\n"
            if verb == "MAIL":
                self.senders.append(line.split(">")[0] + ">")
            if verb == "RCPT":
                if self.refused and self.refused in line:
                    answer = b"550 no such user\r\n"
                else:
                    self.accepted.append(line.strip())
            elif verb == "DATA":
                w.write(b"354 go\r\n")
                self.messages.append((await r.readuntil(b"\r\n.\r\n")).decode())
                if self.drops_at == "message":
                    break
                answer = self.answer
            w.write(answer)
            await w.drain()
            if verb == "QUIT" or (verb == "DATA" and self.drops_at == "answered"):
                break
        if self.holds:
            await r.read()
        w.close()


def replace_mail_client(
    monkeypatch: pytest.MonkeyPatch, send: Callable[..., Awaitable[Any]]
) -> None:
    """Every message goes to `send(message, **settings)`, the settings the SMTP
    client was made with, and no connection is opened."""

    def init(self: Any, **settings: Any) -> None:
        self.settings = settings
        self.protocol = None

    async def enter(self: Any) -> Any:
        return self

    async def leave(self: Any, *error: object) -> None:
        return None

    async def send_message(self: Any, message: Any) -> Any:
        return await send(message, **self.settings)

    def close(self: Any) -> None:
        return None

    monkeypatch.setattr(aiosmtplib.SMTP, "__init__", init)
    monkeypatch.setattr(aiosmtplib.SMTP, "close", close)
    monkeypatch.setattr(aiosmtplib.SMTP, "__aenter__", enter)
    monkeypatch.setattr(aiosmtplib.SMTP, "__aexit__", leave)
    monkeypatch.setattr(aiosmtplib.SMTP, "send_message", send_message)
