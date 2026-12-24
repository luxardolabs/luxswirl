"""Whether somebody may have been told is read from an attempt's steps.

A server that refused the message reached nobody, one that took it reached
somebody, and one sent the whole message that said nothing may have: whatever
the attempt then ends in, its own timeout, its cut-off or a hang-up, and at
whichever step.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.notifications.providers.base import DEFAULT_NETWORK
from app.schemas.notification_delivery_schema import DeliveryOutcome
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.alert_scene import make_scene
from fixtures.mail import MailServer, listening
from fixtures.outbox import deliver_in
from fixtures.outbox_hooks import notification_context
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

EMAIL = {
    "hostname": "127.0.0.1",
    "security": "none",
    "from_email": "from@example.test",
    "to_email": "team@example.test, oncall@example.test",
}
# The provider's own timeout first, or the attempt's cut-off.
LIMITS = pytest.mark.parametrize(
    ("timeout", "attempt"), [(1, 20), (30, 2)], ids=["own-timeout", "cut-off"]
)


async def _deliver(
    kind: str, config: dict[str, Any], attempt: float = 20
) -> DeliveryOutcome:
    return await NotificationCoreService.deliver(
        kind,
        uuid4(),
        config,
        notification_context("n"),
        DEFAULT_NETWORK,
        timeout_seconds=attempt,
    )


# ── Email ───────────────────────────────────────────────────────────────────


@LIMITS
@pytest.mark.parametrize("after", ["answers", "silent", "hangs-up"])
@pytest.mark.parametrize(
    ("answer", "status", "error", "reached"),
    [
        (b"250 ok\r\n", "sent", None, False),
        (b"252 queued\r\n", "sent", None, False),
        (b"554 5.7.1 spam\r\n", "failed", "SMTPDataError (SMTP 554)", False),
        (b"451 later\r\n", "failed", "SMTPDataError (SMTP 451)", False),
        (b"OK queued\r\n", "failed", "SMTPResponseException (ValueError)", True),
        (b"354 go\r\n", "failed", "SMTPDataError (SMTP 354)", True),
    ],
)
async def test_what_the_server_said_of_the_message_stands(
    answer: bytes,
    status: str,
    error: str | None,
    reached: bool,
    after: str,
    timeout: int,
    attempt: float,
) -> None:
    mail = MailServer(
        answer=answer,
        drops_at=None if after == "answers" else "answered",
        holds=after == "silent",
    )
    async with listening(mail) as port:
        config = {**EMAIL, "port": port, "timeout_seconds": timeout}
        outcome = await _deliver("email", config, attempt)

    assert (outcome.status, outcome.error) == (status, error)
    # A sent one is recorded as received by its status.
    assert outcome.reached is reached


@LIMITS
@pytest.mark.parametrize(
    ("refused", "silent_at", "error", "reached"),
    [
        ("@example.test", "RSET", "SMTPRecipientsRefused", False),
        ("oncall@", "answered", "RecipientsRefusedError: 1 of 2", True),
    ],
)
async def test_refused_recipients_are_told_whatever_the_server_does_next(
    refused: str,
    silent_at: str,
    error: str,
    reached: bool,
    timeout: int,
    attempt: float,
) -> None:
    mail = MailServer(refused=refused, drops_at=silent_at, holds=True)
    async with listening(mail) as port:
        config = {**EMAIL, "port": port, "timeout_seconds": timeout}
        outcome = await _deliver("email", config, attempt)

    assert (outcome.error or "").startswith(error), outcome
    assert (outcome.status, outcome.reached) == ("failed", reached)


@pytest.mark.parametrize("silent", [False, True])
async def test_an_outage_whose_mail_was_refused_is_told_late(
    db: AsyncSession, silent: bool
) -> None:
    scene = await make_scene(db)
    mail = MailServer(
        answer=b"554 5.7.1 spam\r\n",
        drops_at="answered" if silent else None,
        holds=silent,
    )
    start = utc_now() - timedelta(minutes=20)
    async with listening(mail) as port:
        scene.provider.provider_type = "email"
        scene.provider.config = {**EMAIL, "port": port, "timeout_seconds": 1}
        await db.flush()
        await scene.fail(start, 0, 0)
        for late in (1, 4, 15, 46):
            await deliver_in(db, now=utc_now() + timedelta(minutes=late))
        refused = len(mail.messages)
        mail.answer, mail.drops_at = b"250 ok\r\n", None
        await scene.age_log(110)
        await scene.fail(start, 1, 2)

    assert refused
    assert len(mail.messages) == refused + 1


# ── Webhook and Home Assistant ──────────────────────────────────────────────


@LIMITS
@pytest.mark.parametrize("kind", ["webhook", "homeassistant"])
@pytest.mark.parametrize(
    ("does", "reached"),
    [
        ("no-handshake", False),
        ("says-nothing", True),
        ("drips", True),
        ("hangs-up", False),
        ("not-http", False),
        ("refuses-then-silent", False),
        ("redirects", False),
    ],
)
async def test_a_post_that_failed_reached_somebody_unless_it_was_refused(
    kind: str, does: str, reached: bool, timeout: int, attempt: float
) -> None:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        if does == "no-handshake":
            await r.read()
            w.close()
            return
        await r.readuntil(b"\r\n\r\n")
        if does == "drips":
            w.write(b"HTTP/1.1 200 OK\r\n")
            try:
                while True:
                    w.write(b"X-Wait: 1\r\n")
                    await w.drain()
                    await asyncio.sleep(0.2 if attempt < timeout else 3)
            except OSError:
                pass
        elif does == "says-nothing":
            await r.read()
        elif does == "not-http":
            w.write(b"SSH-2.0-test\r\n")
        elif does == "refuses-then-silent":
            w.write(b"HTTP/1.1 503 Busy\r\nContent-Length: 9\r\n\r\n")
            await r.read()
        elif does == "redirects":
            w.write(b"HTTP/1.1 302 Found\r\nLocation: /x\r\nContent-Length: 0\r\n\r\n")
        w.close()

    scheme = "https" if does == "no-handshake" else "http"
    async with listening(handle) as port:
        config = {
            "post_url": f"{scheme}://127.0.0.1:{port}/api/webhook/h",
            "timeout": timeout,
        }
        outcome = await _deliver(kind, config, attempt)

    assert (outcome.status, outcome.reached) == ("failed", reached), outcome


async def _posted(headers: dict[str, str]) -> tuple[DeliveryOutcome, list[str]]:
    heads: list[str] = []

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        heads.extend((await r.readuntil(b"\r\n\r\n")).decode().split("\r\n"))
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        w.close()

    async with listening(handle) as port:
        url = f"http://127.0.0.1:{port}/h"
        outcome = await _deliver(
            "webhook", {"post_url": url, "additional_headers": headers}
        )
    return outcome, heads


@pytest.mark.parametrize("name", ["Content-Type", "content-type", "USER-AGENT"])
async def test_a_header_set_in_any_case_replaces_the_apps_own(name: str) -> None:
    outcome, heads = await _posted({name: "text/x-own"})

    assert outcome.status == "sent", outcome
    sent = [h for h in heads if h.lower().startswith(f"{name.lower()}:")]
    assert sent == [f"{name}: text/x-own"]


@pytest.mark.parametrize("name", ["content-length", "Transfer-Encoding"])
async def test_a_stored_header_the_request_sets_itself_is_left_out(name: str) -> None:
    outcome, heads = await _posted({name: "gzip", "X-Own": "1"})

    assert outcome.status == "sent", outcome
    assert "X-Own: 1" in heads
    assert not [h for h in heads if h.endswith("gzip")]
