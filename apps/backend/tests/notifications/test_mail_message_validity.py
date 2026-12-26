"""An alert's email is valid mail, whatever the text and names put in it.

No line is longer than a mail server takes, a name is encoded and its address
is not, the message is dated, and it carries one id however often it is tried.
A provider whose addresses no mail can be sent to is refused by the field's
name when saved; one stored so keeps sending to the addresses it does hold.
"""

from __future__ import annotations

import email
import email.policy
from collections.abc import AsyncIterator
from datetime import timedelta
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.notifications.providers.base import DEFAULT_NETWORK
from app.schemas.notification_delivery_schema import DeliveryOutcome
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.alert_scene import make_scene
from fixtures.factories import make_notification_provider
from fixtures.mail import MailServer, listening
from fixtures.mcp_client import make_mcp_token
from fixtures.outbox import deliver_in
from fixtures.outbox_hooks import notification_context
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PROVIDERS = "/api/v1/admin/notification-providers"
EMAIL = {
    "hostname": "127.0.0.1",
    "port": 25,
    "security": "none",
    "from_email": "from@example.test",
    "to_email": "team@example.test",
}


async def _mailed(
    error: str | None = None, **config: Any
) -> tuple[DeliveryOutcome, MailServer]:
    mail = MailServer()
    context = notification_context("n")
    context.error_message = error
    async with listening(mail) as port:
        outcome = await NotificationCoreService.deliver(
            "email",
            uuid4(),
            {**EMAIL, **config, "port": port},
            context,
            DEFAULT_NETWORK,
            timeout_seconds=20,
        )
    return outcome, mail


def _read(raw: str) -> EmailMessage:
    """A message as a mail reader has it, the doubled periods taken off."""
    text = raw.removesuffix(".\r\n").replace("\r\n..", "\r\n.")
    read = email.message_from_string(text, policy=email.policy.default)
    assert isinstance(read, EmailMessage)
    return read


@pytest.mark.parametrize("size", [500, 4000])
@pytest.mark.parametrize("letter", ["x", "é"])
async def test_no_line_is_longer_than_a_mail_server_takes(
    letter: str, size: int
) -> None:
    """RFC 5321, 4.5.3.1.6: 1000 octets, the line's end included."""
    error = letter * size
    outcome, mail = await _mailed(error, custom_subject="{{ERROR_MESSAGE}}")

    assert outcome.status == "sent", outcome
    (raw,) = mail.messages
    assert max(len(line.encode()) for line in raw.split("\r\n")) <= 998
    message = _read(raw)
    assert message["Subject"] == error
    for kind in ("plain", "html"):
        body = message.get_body((kind,))
        assert body is not None
        assert error in body.get_content()


@pytest.mark.parametrize("name", ["Alerts", "Überwachung", "Überwachung, Köln"])
@pytest.mark.parametrize(
    ("field", "header"), [("from_email", "From"), ("to_email", "To"), ("cc", "Cc")]
)
async def test_a_named_address_is_still_an_address(
    field: str, header: str, name: str
) -> None:
    outcome, mail = await _mailed(**{field: f'"{name}" <ops@example.test>'})

    assert outcome.status == "sent", outcome
    read = _read(mail.messages[0])[header].addresses
    assert [(a.display_name, a.addr_spec) for a in read] == [(name, "ops@example.test")]
    assert "<ops@example.test>" in mail.messages[0]


@pytest.mark.parametrize(
    ("stored", "name", "address"),
    [
        ("LuxSwirl [prod] <a@example.test>", "LuxSwirl [prod]", "a@example.test"),
        ('Lux "prod" [x] <a@example.test>', 'Lux "prod" [x]', "a@example.test"),
        ("Ünï [é] <a@example.test>", "Ünï [é]", "a@example.test"),
        ("ops@home <a@example.test>", "ops@home", "a@example.test"),
        ("a@[192.0.2.1]", "LuxSwirl", "a@[192.0.2.1]"),
        ("Ops <a@[IPv6:2001:db8::1]>", "Ops", "a@[IPv6:2001:db8::1]"),
        ("a@example.test,", "LuxSwirl", "a@example.test"),
        # Refused by a save, sent with by every release that stored it.
        ("a@example.test; b@example.test", "LuxSwirl", "a@example.test"),
        ("a@example.test b@example.test", "LuxSwirl", "a@example.test"),
        ("Ops <a@example.test>; Night <b@example.test>", "Night", "b@example.test"),
        ("[a@example.test]", "LuxSwirl", "a@example.test"),
        ("a@b@example.test", "LuxSwirl", '"a@b"@example.test'),
    ],
)
async def test_a_stored_from_address_is_sent_with_however_it_was_written(
    stored: str, name: str, address: str
) -> None:
    outcome, mail = await _mailed(from_email=stored)

    assert outcome.status == "sent", outcome
    assert mail.senders == [f"MAIL FROM:<{address}>"]
    (sender,) = _read(mail.messages[0])["From"].addresses
    assert (sender.display_name, sender.addr_spec) == (name, address)


async def test_a_hidden_recipient_is_sent_to_and_never_shown() -> None:
    outcome, mail = await _mailed(cc="c@example.test", bcc="H <hidden@example.test>")

    assert outcome.status == "sent", outcome
    assert [line.split("<")[1] for line in mail.accepted] == [
        "team@example.test>",
        "c@example.test>",
        "hidden@example.test>",
    ]
    assert "hidden@example.test" not in mail.messages[0]


async def test_a_message_is_dated_and_named_once_however_often_it_is_tried(
    db: AsyncSession,
) -> None:
    scene = await make_scene(db)
    mail = MailServer(answer=b"451 try later\r\n")
    async with listening(mail) as port:
        scene.provider.provider_type = "email"
        scene.provider.config = {**EMAIL, "port": port}
        await db.flush()
        start = utc_now() - timedelta(minutes=20)
        await scene.fail(start, 0, 0)
        await deliver_in(db, now=utc_now() + timedelta(minutes=1))
        mail.answer = b"250 ok\r\n"
        await deliver_in(db, now=utc_now() + timedelta(minutes=5))
    tried = [_read(raw) for raw in mail.messages]
    _, other = await _mailed()

    assert len(tried) > 1
    assert all(
        abs(parsedate_to_datetime(m["Date"]) - utc_now()) < timedelta(minutes=10)
        for m in tried
    )
    (name,) = {m["Message-ID"] for m in tried}
    assert name.startswith("<") and name.endswith("@example.test>")
    assert _read(other.messages[0])["Message-ID"] != name


# ── What a save takes ───────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


UNUSABLE = [
    "a@example.test; b@example.test",
    "Smith, John <a@example.test>",
    "a@example.test b@example.test",
    "a@",
    "a b@example.test",
]


@pytest.mark.parametrize(
    ("field", "value", "status"),
    [
        *(
            (f, v, 422)
            for f in ("to_email", "cc", "bcc", "from_email")
            for v in UNUSABLE
        ),
        ("from_email", "a@example.test, b@example.test", 422),
        ("to_email", "a@example.test, B <b@example.test>", 201),
        ("to_email", '"Smith, John" <a@example.test>', 201),
        ("to_email", "root@localhost", 201),
        ("from_email", "Überwachung <a@example.test>", 201),
        *(
            (f, v, 201)
            for f in ("to_email", "from_email")
            for v in (
                "LuxSwirl [prod] <a@example.test>",
                "ops@home <a@example.test>",
                "a@[192.0.2.1]",
                "a@example.test,",
            )
        ),
        ("to_email", "Ops [a] <a@example.test>, Ops [b] <b@example.test>", 201),
    ],
)
async def test_only_addresses_mail_can_be_sent_to_are_saved(
    db: AsyncSession, client: AsyncClient, field: str, value: str, status: int
) -> None:
    _, token = await make_mcp_token(db, "editor", ["*"])
    made = await client.post(
        PROVIDERS,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "provider_type": "email",
            "friendly_name": "p",
            "config": {**EMAIL, field: value},
        },
    )

    assert made.status_code == status, made.text
    if status == 422:
        assert f"{field} must be" in made.text
        assert "example.test" not in made.text
    else:
        assert made.json()["data"]["config"][field] == value


async def test_a_stored_list_partly_usable_is_sent_to_what_it_holds() -> None:
    outcome, mail = await _mailed(
        to_email="Smith, John <a@example.test>", cc="a@example.test; b@example.test"
    )

    assert outcome.status == "sent", outcome
    assert mail.accepted == ["RCPT TO:<a@example.test>"]


async def test_a_stored_list_with_no_address_fails_by_its_name() -> None:
    outcome, mail = await _mailed(to_email="a@example.test; b@example.test")

    assert (outcome.status, outcome.retryable, outcome.reached) == (
        "failed",
        False,
        False,
    )
    assert "to_email must be" in (outcome.error or "")
    assert "example.test" not in (outcome.error or "")
    assert mail.accepted == []


@pytest.mark.parametrize("given", [5, ["a"], {"a": "b"}, True])
@pytest.mark.parametrize("kind", ["email", "webhook"])
async def test_a_custom_message_that_is_not_text_is_refused_by_its_name(
    db: AsyncSession, client: AsyncClient, kind: str, given: object
) -> None:
    config = EMAIL if kind == "email" else {"post_url": "http://127.0.0.1:9/h"}
    _, token = await make_mcp_token(db, "editor", ["*"])
    made = await client.post(
        PROVIDERS,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "provider_type": kind,
            "friendly_name": "p",
            "config": {**config, "custom_message": given},
        },
    )

    assert made.status_code == 422, made.text
    assert "custom_message must be text" in made.text


async def test_a_stored_custom_message_that_is_not_text_is_left_out() -> None:
    outcome, mail = await _mailed(custom_message=5)

    assert outcome.status == "sent", outcome
    body = _read(mail.messages[0]).get_body(("plain",))
    assert body is not None
    assert "Check: n" in body.get_content()


# ── A rate limit ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stored", "sent", "status"),
    [
        ((None, 60), {"rate_limit_count": 1, "rate_limit_window_minutes": None}, 422),
        ((1, 60), {"rate_limit_window_minutes": None}, 422),
        ((None, None), {"rate_limit_count": 1}, 422),
        ((None, 60), {"rate_limit_count": 1}, 200),
        (
            (None, None),
            {"rate_limit_count": 1, "rate_limit_window_minutes": 5},
            200,
        ),
        ((1, 60), {"rate_limit_count": None, "rate_limit_window_minutes": None}, 200),
        # One stored so before is still renamed and switched off.
        ((1, None), {"friendly_name": "new", "is_enabled": False}, 200),
    ],
)
async def test_a_rate_limit_always_has_its_window(
    db: AsyncSession,
    client: AsyncClient,
    stored: tuple[int | None, int | None],
    sent: dict[str, Any],
    status: int,
) -> None:
    provider = make_notification_provider()
    db.add(provider)
    await db.flush()
    # A null window is only ever an update's: a new row's is 60.
    provider.rate_limit_count, provider.rate_limit_window_minutes = stored
    await db.flush()
    _, token = await make_mcp_token(db, "editor", ["*"])
    headers = {"Authorization": f"Bearer {token}"}

    saved = await client.patch(f"{PROVIDERS}/{provider.id}", headers=headers, json=sent)

    assert saved.status_code == status, saved.text
    if status == 422:
        assert "rate_limit_window_minutes" in saved.text
        await db.refresh(provider)
        assert (provider.rate_limit_count, provider.rate_limit_window_minutes) == stored


@pytest.mark.parametrize(("window", "stored"), [(None, 60), (5, 5)])
async def test_a_provider_is_made_with_a_rate_limit_that_limits(
    db: AsyncSession, client: AsyncClient, window: int | None, stored: int
) -> None:
    _, token = await make_mcp_token(db, "editor", ["*"])
    made = await client.post(
        PROVIDERS,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "provider_type": "webhook",
            "friendly_name": "w",
            "config": {"post_url": "http://127.0.0.1:9/h"},
            "rate_limit_count": 1,
            "rate_limit_window_minutes": window,
        },
    )

    assert made.status_code == 201, made.text
    assert made.json()["data"]["rate_limit_window_minutes"] == stored
