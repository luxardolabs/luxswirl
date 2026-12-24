"""What a provider makes of the answer it gets.

An endpoint's answer is its status alone: its body is never read, however large.
An email's subject is one line, whatever the text put in it. A recipient the
mail server refused is a failure, told by count and code, not a success. Apart
from how it ended, each send says whether somebody received it, or may have.
"""

from __future__ import annotations

import asyncio
import time
import zlib
from typing import Any

import httpx
import pytest
from app.notifications.providers.base import DEFAULT_NETWORK
from app.notifications.registry import NotificationRegistry
from app.schemas.notification_delivery_schema import DeliveryOutcome
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.factories import make_notification_provider
from fixtures.mail import MailServer, listening
from fixtures.outbox_hooks import notification_context

pytestmark = pytest.mark.integration

EMAIL = {
    "hostname": "127.0.0.1",
    "security": "none",
    "from_email": "from@example.test",
    "to_email": "team@example.test, oncall@example.test",
}


async def _deliver(
    kind: str, config: dict[str, Any], *, timeout_seconds: float = 20
) -> DeliveryOutcome:
    return await NotificationCoreService.deliver(
        kind,
        make_notification_provider().id,
        config,
        notification_context("n"),
        DEFAULT_NETWORK,
        timeout_seconds=timeout_seconds,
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
    async with listening(handle) as port:
        outcome = await _deliver(
            kind, {"post_url": f"http://127.0.0.1:{port}/api/webhook/h"}
        )

    assert (outcome.error or "").startswith(error or ""), outcome
    assert (outcome.error is None) == (error is None), outcome
    assert read == []


@pytest.mark.parametrize(
    "between", ["", "\n", "\r", "\r\n", "\v", "\f", "\x85", "\u2028"]
)
async def test_a_line_break_in_the_text_never_stops_the_email(between: str) -> None:
    mail = MailServer()
    async with listening(mail) as port:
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
    async with listening(mail) as port:
        outcome = await _deliver("email", {**EMAIL, "port": port})

    assert (outcome.status, len(mail.accepted)) == ("sent", 2)


async def test_a_refused_recipient_is_a_failure_told_by_count_and_code() -> None:
    mail = MailServer(refused="oncall@")
    async with listening(mail) as port:
        outcome = await _deliver("email", {**EMAIL, "port": port})

    assert len(mail.accepted) == 1
    assert (outcome.status, outcome.error) == (
        "failed",
        "RecipientsRefusedError: 1 of 2 recipients refused (SMTP 550)",
    )
    # The other recipient has it: another attempt would send it to them again.
    assert (outcome.retryable, outcome.reached) == (False, True)


@pytest.mark.parametrize("kind", ["webhook", "homeassistant"])
@pytest.mark.parametrize(
    ("answer", "error", "reached"),
    [
        ("late", "ReadTimeout", True),
        ("none", "RemoteProtocolError", False),
        ("unread", "", False),
        ("503 Busy", "HTTP 503", False),
        ("404 Gone", "HTTP 404", False),
        ("refused", "ConnectError", False),
        ("no-tls", "ConnectError", False),
    ],
)
async def test_a_post_whose_answer_never_came_may_have_arrived(
    kind: str, answer: str, error: str, reached: bool
) -> None:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        if answer not in ("no-tls", "unread"):
            await r.readuntil(b"\r\n\r\n")
        if answer == "late":
            await r.read()
        elif answer[0].isdigit():
            w.write(f"HTTP/1.1 {answer}\r\nContent-Length: 0\r\n\r\n".encode())
        w.close()

    scheme = "https" if answer == "no-tls" else "http"
    async with listening(handle) as listened:
        # Nothing listens on port 1.
        port = 1 if answer == "refused" else listened
        outcome = await _deliver(
            kind,
            {"post_url": f"{scheme}://127.0.0.1:{port}/api/webhook/h", "timeout": 1},
        )

    assert (outcome.error or "").startswith(error), outcome
    assert (outcome.status, outcome.reached) == ("failed", reached), outcome


@pytest.mark.parametrize(
    ("drops_at", "reached"),
    [
        ("EHLO", False),
        ("MAIL", False),
        ("RCPT", False),
        ("DATA", False),
        ("message", True),
    ],
)
async def test_an_email_may_have_arrived_once_its_message_was_handed_over(
    drops_at: str, reached: bool
) -> None:
    async with listening(MailServer(drops_at=drops_at)) as port:
        outcome = await _deliver("email", {**EMAIL, "port": port})

    assert (outcome.status, outcome.retryable) == ("failed", True), outcome
    assert outcome.reached is reached


@pytest.mark.parametrize(
    ("holds_at", "reached"), [("RCPT", False), ("DATA", False), ("message", True)]
)
@pytest.mark.parametrize(
    ("timeout", "error"), [(1, "SMTPReadTimeoutError"), (30, "TimeoutError")]
)
async def test_an_email_cut_off_may_have_arrived_once_handed_over(
    timeout: int, error: str, holds_at: str, reached: bool
) -> None:
    """By the provider's own timeout, or by the attempt's, which ends it then."""
    began = time.monotonic()
    async with listening(MailServer(drops_at=holds_at, holds=True)) as port:
        config = {**EMAIL, "port": port, "timeout_seconds": timeout}
        outcome = await _deliver("email", config, timeout_seconds=2)
    assert time.monotonic() - began < 15

    assert (outcome.error or "").startswith(error), outcome
    assert outcome.reached is reached


async def test_an_email_every_recipient_of_which_was_refused_reached_nobody() -> None:
    async with listening(MailServer(refused="@example.test")) as port:
        outcome = await _deliver("email", {**EMAIL, "port": port})

    assert (outcome.status, outcome.reached) == ("failed", False)


@pytest.mark.parametrize("holds", [True, False], ids=["silent", "hangs-up"])
async def test_a_message_the_server_took_is_sent_whatever_its_goodbye(
    holds: bool,
) -> None:
    """The attempt ends at 3 s, the provider's own timeout long after it."""
    mail = MailServer(drops_at="QUIT", holds=holds)
    async with listening(mail) as port:
        config = {**EMAIL, "port": port, "timeout_seconds": 60}
        outcome = await _deliver("email", config, timeout_seconds=3)

    assert (outcome.status, len(mail.messages)) == ("sent", 1), outcome


async def test_a_line_that_is_a_period_does_not_end_the_message() -> None:
    mail = MailServer()
    async with listening(mail) as port:
        provider = NotificationRegistry.create_provider(
            "email", {**EMAIL, "port": port}, DEFAULT_NETWORK
        )
        context = notification_context("shop")
        context.error_message = "one\n.\n..two\nend"
        await provider.send(context)

    # As the server reads it: a line's first period, doubled on the way, taken off.
    (message,) = mail.messages
    lines = [line.removeprefix(".") for line in message.split("\r\n")[:-2]]
    assert "one\n.\n..two\nend" in "\n".join(lines)
