"""What a provider makes of the answer it gets.

An endpoint's answer is its status alone: its body is never read, however large.
An email's subject is one line, whatever the text put in it. A recipient the
mail server refused is a failure, told by count and code, not a success.
"""

from __future__ import annotations

import asyncio
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from app.notifications.providers.base import DEFAULT_NETWORK
from app.notifications.registry import NotificationRegistry
from app.schemas.notification_delivery_schema import DeliveryOutcome
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.factories import make_notification_provider
from fixtures.outbox_hooks import notification_context

pytestmark = pytest.mark.integration

EMAIL = {
    "hostname": "127.0.0.1",
    "security": "none",
    "from_email": "from@example.test",
    "to_email": "team@example.test, oncall@example.test",
}


@asynccontextmanager
async def _listening(handle: Any) -> AsyncIterator[int]:
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


async def _deliver(kind: str, config: dict[str, Any]) -> DeliveryOutcome:
    return await NotificationCoreService.deliver(
        kind,
        make_notification_provider().id,
        config,
        notification_context("n"),
        DEFAULT_NETWORK,
        timeout_seconds=20,
    )


@pytest.mark.parametrize("kind", ["webhook", "homeassistant"])
@pytest.mark.parametrize(
    ("status", "error"), [("200 OK", None), ("500 No", "HTTP 500")]
)
async def test_an_endpoints_answer_is_judged_without_its_body(
    monkeypatch: pytest.MonkeyPatch, kind: str, status: str, error: str | None
) -> None:
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    body = b"".join(packer.compress(bytes(1 << 20)) for _ in range(40))
    body += packer.flush()

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await r.readuntil(b"\r\n\r\n")
        w.write(
            f"HTTP/1.1 {status}\r\nContent-Encoding: gzip\r\nConnection: close\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        w.close()

    read: list[int] = []
    real = httpx.Response.aread

    async def aread(self: httpx.Response) -> bytes:
        content = await real(self)
        read.append(len(content))
        return content

    monkeypatch.setattr(httpx.Response, "aread", aread)
    async with _listening(handle) as port:
        outcome = await _deliver(
            kind, {"post_url": f"http://127.0.0.1:{port}/api/webhook/h"}
        )

    assert (outcome.error or "").startswith(error or ""), outcome
    assert (outcome.error is None) == (error is None), outcome
    assert read == []


class MailServer:
    """A plain SMTP server that refuses the recipients naming `refused`."""

    def __init__(self, refused: str = "") -> None:
        self.refused = refused
        self.accepted: list[str] = []
        self.messages: list[str] = []

    async def __call__(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.write(b"220 test\r\n")
        while line := (await r.readline()).decode():
            verb = line[:4].upper()
            answer = b"250 ok\r\n"
            if verb == "RCPT":
                if self.refused and self.refused in line:
                    answer = b"550 no such user\r\n"
                else:
                    self.accepted.append(line.strip())
            elif verb == "DATA":
                w.write(b"354 go\r\n")
                self.messages.append((await r.readuntil(b"\r\n.\r\n")).decode())
            w.write(answer)
            await w.drain()
            if verb == "QUIT":
                break
        w.close()


@pytest.mark.parametrize(
    "between", ["", "\n", "\r", "\r\n", "\v", "\f", "\x85", "\u2028"]
)
async def test_a_line_break_in_the_text_never_stops_the_email(between: str) -> None:
    mail = MailServer()
    async with _listening(mail) as port:
        provider = NotificationRegistry.create_provider(
            "email",
            {**EMAIL, "port": port, "custom_subject": "{{ERROR_MESSAGE}}"},
            DEFAULT_NETWORK,
        )
        context = notification_context("shop")
        context.error_message = f"one{between}Bcc: x@example.test"
        await provider.send(context)

    assert len(mail.messages) == 1
    headers = mail.messages[0].split("\r\n\r\n")[0].splitlines()
    assert not [line for line in headers if line.startswith("Bcc")]


async def test_every_recipient_taken_is_sent() -> None:
    mail = MailServer()
    async with _listening(mail) as port:
        outcome = await _deliver("email", {**EMAIL, "port": port})

    assert (outcome.status, len(mail.accepted)) == ("sent", 2)


async def test_a_refused_recipient_is_a_failure_told_by_count_and_code() -> None:
    mail = MailServer(refused="oncall@")
    async with _listening(mail) as port:
        outcome = await _deliver("email", {**EMAIL, "port": port})

    assert len(mail.accepted) == 1
    assert (outcome.status, outcome.error) == (
        "failed",
        "RecipientsRefusedError: 1 of 2 recipients refused (SMTP 550)",
    )
    # The other recipient has it: another attempt would send it to them again.
    assert outcome.retryable is False
