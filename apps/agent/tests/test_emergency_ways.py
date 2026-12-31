"""The ways out of an agent that watches its server, over real sockets: a webhook that is
signed, and a mail server of any kind."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import socket
import ssl
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from app.agent import emergency_ways
from app.agent.emergency_message import (
    Failing,
    Message,
    Sender,
    failing_from,
    outage_message,
    trial_message,
)
from app.agent.emergency_settings import (
    EmergencySettings,
    MailSettings,
    Security,
    WebhookSettings,
)
from app.agent.emergency_ways import (
    SIGNATURE_HEADER,
    MailWay,
    NotSentError,
    WebhookWay,
    ways_of,
)
from app.checks._json_assertions import value_failure
from app.shared.log_redaction import hide_in_logs
from test_tcp_tls import _server_context

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 31, 6, 17, tzinfo=UTC)
SECRET = "a-shared-secret-of-the-webhook"
PATH = "/hooks/T0001/B0002/zq7-credential-in-the-path"
PASSWORD = "abcd-efgh-ijkl-mnop"


def _failing(name: str, **over: Any) -> Failing:
    result = {
        "check_id": name,
        "display_name": name,
        "check_type": "http",
        "target": "https://user:hunter2@shop.example/cart?key=abc",
        "success": False,
        "error": "timed out",
        **over,
    }
    return failing_from(result, NOW)


def _outage(*failing: Failing, agent: str = "store") -> Message:
    return outage_message(
        Sender("a1", agent),
        can_reach=False,
        since=NOW,
        why=["no connection to it could be made"],
        failing=failing,
        listed=False,
        now=NOW,
    )


# ── The webhook ──────────────────────────────────────────────────────────────


class Webhook:
    """A real endpoint: what it was sent, and what it answers."""

    def __init__(self) -> None:
        self.got: list[dict[str, Any]] = []
        self.signed: list[tuple[str, bytes]] = []
        self.status = 204
        self.silent = False
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{PATH}"

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        lines = [line.split(": ", 1) for line in head.split("\r\n")[1:] if ": " in line]
        headers = {name.lower(): value for name, value in lines}
        body = await reader.readexactly(int(headers["content-length"]))
        assert head.startswith(f"POST {PATH} ")
        self.got.append(json.loads(body))
        self.signed.append((headers.get(SIGNATURE_HEADER.lower(), ""), body))
        if self.silent:
            await asyncio.sleep(30)
        writer.write(f"HTTP/1.1 {self.status} X\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()


@pytest_asyncio.fixture
async def webhook() -> AsyncIterator[Webhook]:
    hook = Webhook()
    server = await asyncio.start_server(hook.serve, "127.0.0.1", 0)
    hook.port = server.sockets[0].getsockname()[1]
    yield hook
    server.close()


async def _post(url: str, message: Message, secret: str | None = None) -> None:
    way = WebhookWay(WebhookSettings(url, secret))
    try:
        await way.send(message, "m1")
    finally:
        await way.aclose()


async def test_the_webhook_is_given_the_outage_and_no_signature(
    webhook: Webhook,
) -> None:
    await _post(webhook.url, _outage(_failing("Shop")))
    [got] = webhook.got
    assert got["source"] == "luxswirl-agent"
    assert got["event"] == "server_unreachable"
    assert (got["status"], got["is_recovery"], got["is_test"]) == (
        "error",
        False,
        False,
    )
    assert got["agent_name"] == "store"
    assert got["since"] == "2026-12-31T06:17:00+00:00"
    assert got["message_id"] == "m1"
    assert got["failing_checks"] == [
        {
            "check_id": "Shop",
            "check_name": "Shop",
            "check_type": "http",
            "target": "shop.example",
            "error_message": "timed out",
            "failing_since": "2026-12-31T06:17:00+00:00",
            "is_new": True,
        }
    ]
    assert webhook.signed[0][0] == ""


async def test_the_signature_covers_the_time_and_the_body(webhook: Webhook) -> None:
    await _post(webhook.url, _outage(), SECRET)
    [(header, body)] = webhook.signed
    at, _, signed = header.removeprefix("t=").partition(",v1=")
    expected = hmac.new(SECRET.encode(), f"{at}.".encode() + body, hashlib.sha256)
    assert signed == expected.hexdigest()
    assert abs(int(at) - time.time()) < 60


async def test_a_webhook_that_refuses_took_nothing(webhook: Webhook) -> None:
    webhook.status = 500
    with pytest.raises(NotSentError, match="^the webhook answered HTTP 500$"):
        await _post(webhook.url, _outage())


async def test_one_sent_whole_and_never_answered_counts_as_taken(
    webhook: Webhook, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(emergency_ways, "POST_SECONDS", 0.5)
    webhook.silent = True
    await _post(webhook.url, _outage())
    assert len(webhook.got) == 1


async def test_a_webhook_that_trickles_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(emergency_ways, "POST_SECONDS", 0.5)

    async def serve(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            await r.readuntil(b"\r\n\r\n")
            w.write(b"HTTP/1.1 200 X\r\n")
            while True:
                w.write(b"X-A: b\r\n")
                await w.drain()
                await asyncio.sleep(0.05)
        except ConnectionError:
            pass

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    began = time.monotonic()
    await _post(f"http://127.0.0.1:{port}/x", _outage())
    assert time.monotonic() - began < 3
    server.close()


@pytest.mark.parametrize("way", ["webhook", "email"])
async def test_a_metadata_address_is_never_dialled(way: str) -> None:
    hook = WebhookSettings("https://169.254.169.254/x")
    mail = MailSettings("169.254.169.254", 25, "none", "a@x.example", ("b@x.example",))
    [one] = ways_of(
        EmergencySettings(webhook=hook)
        if way == "webhook"
        else EmergencySettings(mail=mail)
    )
    with pytest.raises(NotSentError, match="never connected to"):
        await one.send(_outage(), "m1")
    await one.aclose()


async def test_a_webhook_that_is_not_there_is_said(unused_port: int) -> None:
    with pytest.raises(NotSentError, match="could not be connected to"):
        await _post(f"http://127.0.0.1:{unused_port}/x", _outage())


@pytest.fixture
def unused_port() -> int:
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        port: int = held.getsockname()[1]
    return port


# ── Mail ─────────────────────────────────────────────────────────────────────


class MailServer:
    """A mail server: with STARTTLS or a login where asked, and what it refuses."""

    def __init__(self, context: ssl.SSLContext | None = None) -> None:
        self.context = context
        self.wants_login = False
        self.login_answer = b"235 ok\r\n"
        self.refused = ""
        self.answer = b"250 ok\r\n"
        self.silent_at: bytes | None = None
        self.logins: list[tuple[str, str, bool]] = []
        self.taken: list[EmailMessage] = []
        self.recipients: list[str] = []

    async def __call__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        secure = writer.get_extra_info("sslcontext") is not None
        writer.write(b"220 test ESMTP\r\n")
        try:
            while line := await reader.readline():
                verb = line[:4].upper()
                if verb == self.silent_at:
                    await asyncio.sleep(30)
                if verb == b"EHLO":
                    offers = [b"test"]
                    if self.context and not secure:
                        offers.append(b"STARTTLS")
                    if self.wants_login:
                        offers.append(b"AUTH PLAIN LOGIN")
                    for offer in offers[:-1]:
                        writer.write(b"250-" + offer + b"\r\n")
                    writer.write(b"250 " + offers[-1] + b"\r\n")
                elif verb == b"STAR":
                    assert self.context is not None
                    writer.write(b"220 go\r\n")
                    await writer.drain()
                    await writer.start_tls(self.context)
                    secure = True
                elif verb == b"AUTH":
                    said = base64.b64decode(line.split()[2]).decode().split("\0")
                    self.logins.append((said[1], said[2], secure))
                    writer.write(self.login_answer)
                elif verb == b"RCPT":
                    if self.refused and self.refused.encode() in line:
                        writer.write(b"550 no such user\r\n")
                    else:
                        self.recipients.append(
                            line.decode().split("<")[1].split(">")[0]
                        )
                        writer.write(b"250 ok\r\n")
                elif verb == b"DATA":
                    writer.write(b"354 go\r\n")
                    raw = (await reader.readuntil(b"\r\n.\r\n"))[:-3]
                    read = message_from_bytes(raw, policy=policy.default)
                    assert isinstance(read, EmailMessage)
                    if self.answer.startswith(b"2"):
                        self.taken.append(read)
                    writer.write(self.answer)
                else:
                    writer.write(b"250 ok\r\n")
                await writer.drain()
        except ConnectionError, ssl.SSLError:
            pass
        finally:
            writer.close()

    @asynccontextmanager
    async def on(self, *, implicit: bool = False) -> AsyncIterator[int]:
        server = await asyncio.start_server(
            self, "127.0.0.1", 0, ssl=self.context if implicit else None
        )
        yield server.sockets[0].getsockname()[1]
        server.close()


def _mail(port: int, security: Security = "none", **over: Any) -> MailWay:
    settings = {
        "host": "127.0.0.1",
        "port": port,
        "security": security,
        "sender": "luxswirl@example.com",
        "to": ("me@example.com",),
        **over,
    }
    return MailWay(MailSettings(**settings))


@pytest.fixture
def context(tmp_path: Path) -> ssl.SSLContext:
    return _server_context(tmp_path, datetime.now(UTC) + timedelta(days=30))


@pytest.fixture
def trusts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """The client trusts the test server's certificate, whatever name it has."""
    real = ssl.create_default_context

    def trusting() -> ssl.SSLContext:
        made = real(cafile=str(tmp_path / "server.pem"))
        made.check_hostname = False
        return made

    monkeypatch.setattr(ssl, "create_default_context", trusting)
    yield


async def test_a_mail_says_who_and_what_and_is_no_bulk_to_answer() -> None:
    server = MailServer()
    async with server.on() as port:
        way = _mail(port, to=("me@example.com", "you@example.com"))
        await way.send(_outage(_failing("Café, ü")), "m1")
    [mail] = server.taken
    assert server.recipients == ["me@example.com", "you@example.com"]
    assert mail["Subject"] == (
        "[LuxSwirl] store cannot reach LuxSwirl, since 2026-12-31 06:17 UTC"
    )
    assert mail["From"] == "LuxSwirl <luxswirl@example.com>"
    assert mail["Message-ID"] == "<m1@example.com>"
    assert mail["Auto-Submitted"] == "auto-generated"
    assert "Café, ü (http, shop.example): timed out" in mail.get_content()


async def test_a_name_puts_no_header_into_a_mail() -> None:
    server = MailServer()
    name = "x\r\nBcc: a@b.example =?utf-8?q?=0D=0ABcc:_c@d.example?="
    async with server.on() as port:
        await _mail(port).send(_outage(_failing(name), agent=name), "m1")
        long = trial_message(Sender("a1", "n" * 5000), every_days=7, now=NOW)
        await _mail(port).send(long, "m2")
    assert [mail["Bcc"] for mail in server.taken] == [None, None]
    assert server.recipients == ["me@example.com"] * 2


@pytest.mark.parametrize("security", ["starttls", "ssl"])
@pytest.mark.usefixtures("trusts")
async def test_the_login_goes_over_tls(
    context: ssl.SSLContext, security: Security
) -> None:
    server = MailServer(context)
    server.wants_login = True
    async with server.on(implicit=security == "ssl") as port:
        way = _mail(port, security, user="lux", password=PASSWORD)
        await way.send(_outage(), "m1")
    assert server.logins == [("lux", PASSWORD, True)]
    assert len(server.taken) == 1


@pytest.mark.parametrize("security", ["starttls", "ssl"])
async def test_a_certificate_nobody_signed_is_given_no_login(
    context: ssl.SSLContext, security: Security
) -> None:
    server = MailServer(context)
    server.wants_login = True
    async with server.on(implicit=security == "ssl") as port:
        way = _mail(port, security, user="lux", password=PASSWORD)
        with pytest.raises(NotSentError, match="certificate or TLS"):
            await way.send(_outage(), "m1")
    assert server.logins == server.taken == []


async def test_a_server_that_offers_no_starttls_is_given_no_login() -> None:
    server = MailServer()
    server.wants_login = True
    async with server.on() as port:
        way = _mail(port, "starttls", user="lux", password=PASSWORD)
        with pytest.raises(NotSentError):
            await way.send(_outage(), "m1")
    assert server.logins == server.taken == []


def _refuses_login(server: MailServer) -> None:
    server.wants_login = True
    server.login_answer = f"535 bad {PASSWORD}\r\n".encode()


def _refuses_all(server: MailServer) -> None:
    server.refused = "me@example.com"


def _refuses_message(server: MailServer) -> None:
    server.answer = f"554 spam {PASSWORD}\r\n".encode()


@pytest.mark.parametrize(
    ("refuse", "said"),
    [
        (_refuses_login, "the mail server refused the login (SMTP 535)"),
        (_refuses_all, "the mail server refused every recipient (SMTP 550)"),
        (_refuses_message, "the mail server refused the message (SMTP 554)"),
    ],
)
async def test_what_the_server_says_is_told_by_its_code_alone(
    refuse: Callable[[MailServer], None], said: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server = MailServer()
    refuse(server)
    login = {"user": "lux", "password": PASSWORD} if server.wants_login else {}
    async with server.on() as port:
        with pytest.raises(NotSentError) as refused:
            await _mail(port, **login).send(_outage(), "m1")
    assert str(refused.value) == said
    assert PASSWORD not in caplog.text


async def test_one_taken_for_some_is_taken() -> None:
    server = MailServer()
    server.refused = "me@example.com"
    async with server.on() as port:
        await _mail(port, to=("me@example.com", "you@example.com")).send(_outage(), "m")
    assert len(server.taken) == 1


async def test_a_mail_server_that_falls_silent_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(emergency_ways, "MAIL_SECONDS", 0.5)
    server = MailServer()
    server.silent_at = b"MAIL"
    async with server.on() as port:
        with pytest.raises(NotSentError, match="did not answer in time"):
            await _mail(port).send(_outage(), "m1")


async def test_a_mail_server_that_is_not_there_is_said(unused_port: int) -> None:
    with pytest.raises(NotSentError, match="could not be connected to"):
        await _mail(unused_port).send(_outage(), "m1")


# ── What a message holds of a check ──────────────────────────────────────────

TOKEN = "S3cr3tValue-9f8a7b6c"


@pytest.mark.parametrize(
    "error",
    [
        f"mysql://root:{TOKEN}@db.example/x refused",
        f"GET https://shop.example/login?token={TOKEN} failed",
        f"redirected to https://shop.example/cb?x=1&ref={TOKEN}",
        f"https://{TOKEN}@shop.example/ refused",
        f"net::ERR_FAILED at https://chat.example/a/b/{TOKEN}",
        f"Authorization: Bearer {TOKEN}",
        f"asked for odd {TOKEN}@db.lan",
        f"could not read odd host=db.lan password={TOKEN}",
        f"the stored secret {TOKEN[::-1]} came back",
    ],
)
@pytest.mark.parametrize("check_type", ["http", "synthetic"])
def test_no_credential_of_the_error_goes_out(error: str, check_type: str) -> None:
    hide_in_logs([TOKEN[::-1]])
    target = error.partition("odd ")[2] or "https://shop.example"
    failing = _failing("Shop", check_type=check_type, error=error, target=target)
    message = _outage(failing)
    sent = json.dumps(message.fields) + message.text
    assert "Shop" in sent
    assert TOKEN not in sent
    assert TOKEN[::-1] not in sent


@pytest.mark.parametrize(
    ("reported", "shown"),
    [
        ("TimeoutError", "Synthetic check failed: TimeoutError"),
        ("AcmeLoginRefused", "Synthetic check failed"),
        (None, "Synthetic check failed"),
    ],
)
def test_a_scripts_error_is_told_as_the_type_of_what_failed(
    reported: str | None, shown: str
) -> None:
    failing = _failing(
        "Shop",
        check_type="synthetic",
        error="Script execution failed: no order 4711 for jo@example.com",
        metrics={"synthetic": {"error_type": reported}},
    )
    assert failing.error == shown


@pytest.mark.parametrize(
    ("kind", "shown"),
    [
        ("content_mismatch", "Response did not match what the check expects"),
        ("http_status", "Unexpected HTTP status"),
        ("connection_refused", "Connection refused"),
    ],
)
def test_a_failure_is_told_by_its_kind_never_by_what_the_target_answered(
    kind: str, shown: str
) -> None:
    said = value_failure(
        1, {"query": "session.id", "op": "eq", "value": "none"}, "9f27c1-the-session"
    )
    assert "9f27c1" in said
    assert _failing("Shop", error=said, error_kind=kind).error == shown


def test_a_failure_of_no_known_kind_quotes_nothing_of_the_target() -> None:
    """The whole target goes first: masked, one no pattern reads would leave its end."""
    target = 'https://prom.example/q?query=up{job="x"}&k=quoted-in-part'
    failing = _failing(
        "Shop",
        error=f"bad target {target}",
        target=target,
        error_kind="of_a_later_release",
    )
    assert failing.error is not None
    assert failing.error.startswith("bad target https://prom.example")
    assert "quoted-in-part" not in failing.error


def test_a_message_names_fifty_checks_and_counts_the_rest() -> None:
    message = _outage(*[_failing(f"check-{n:03}") for n in range(80)])
    assert message.fields["failing_count"] == 80
    assert len(message.fields["failing_checks"]) == 50
    assert "80 of this agent's own checks fail now:" in message.text
    assert "- and 30 more" in message.text
