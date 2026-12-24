"""A provider's config is read by its fields' types.

Saved, a value of the wrong type is refused by its field's name, never quoting
the value. Read from a stored row, an optional field's bad value falls back to
its default, so no text is ever a file to open or a way to turn certificate
checks off.
"""

from __future__ import annotations

import ssl
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.notification_provider_model import NotificationProvider
from app.notifications.providers import homeassistant, webhook
from app.notifications.providers.base import DEFAULT_NETWORK, BaseNotificationProvider
from app.notifications.registry import NotificationRegistry
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.factories import make_notification_provider
from fixtures.mail import replace_mail_client
from fixtures.mcp_client import make_mcp_token
from fixtures.outbox_hooks import notification_context
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PROVIDERS = "/api/v1/admin/notification-providers"
MARKED = "marked-value"
HOOK = "http://127.0.0.1:9/api/webhook/h"
EMAIL = {
    "hostname": "127.0.0.1",
    "port": 2525,
    "security": "starttls",
    "from_email": "from@example.test",
    "to_email": "to@example.test",
}


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _save(
    db: AsyncSession, client: AsyncClient, kind: str, config: dict[str, Any]
) -> tuple[int, Any]:
    _, token = await make_mcp_token(db, "editor", ["*"])
    made = await client.post(
        PROVIDERS,
        headers={"Authorization": f"Bearer {token}"},
        json={"provider_type": kind, "friendly_name": "p", "config": config},
    )
    if made.status_code == 201:
        # The row's: the answer hides what can hold a secret.
        row = await db.get(NotificationProvider, UUID(made.json()["data"]["id"]))
        assert row is not None
        return 201, row.config
    return made.status_code, made.text


def _base(kind: str) -> dict[str, Any]:
    return dict(EMAIL) if kind == "email" else {"post_url": HOOK}


ABSENT = object()


@pytest.mark.parametrize(
    ("kind", "field", "given", "stored"),
    [
        ("webhook", "verify_ssl", False, False),
        ("webhook", "verify_ssl", "false", False),
        ("webhook", "verify_ssl", "Off", False),
        ("webhook", "verify_ssl", 0, False),
        ("webhook", "verify_ssl", "yes", True),
        ("webhook", "verify_ssl", "", ABSENT),
        ("webhook", "verify_ssl", None, ABSENT),
        ("homeassistant", "verify_ssl", "no", False),
        ("webhook", "timeout", "10", 10),
        ("webhook", "timeout", 60, 60),
        ("webhook", "timeout", "", ABSENT),
        ("webhook", "additional_headers", "", ABSENT),
        ("webhook", "additional_headers", None, ABSENT),
        ("webhook", "additional_headers", '{"X-A": "b"}', {"X-A": "b"}),
        ("webhook", "request_body_preset", "", ABSENT),
        ("email", "ignore_tls_error", "false", False),
        ("email", "ignore_tls_error", "true", True),
        ("email", "port", "587", 587),
        ("email", "password", 12345678, "12345678"),
        ("email", "password", "00123456", "00123456"),
        ("email", "username", 1234, "1234"),
        ("email", "custom_subject", 2026, "2026"),
        ("email", "cc", "", ABSENT),
        # Unknown to the schema, and used by the email itself.
        ("email", "custom_message", "{{NAME}}\nis down", "{{NAME}}\nis down"),
    ],
)
async def test_a_value_is_stored_as_its_fields_type(
    db: AsyncSession,
    client: AsyncClient,
    kind: str,
    field: str,
    given: object,
    stored: object,
) -> None:
    status, config = await _save(db, client, kind, {**_base(kind), field: given})

    assert status == 201, config
    value = config.get(field, ABSENT)
    assert (type(value), value) == (type(stored), stored)


@pytest.mark.parametrize(
    ("kind", "field", "given"),
    [
        ("webhook", "verify_ssl", f"/{MARKED}"),
        ("webhook", "verify_ssl", 2),
        ("webhook", "verify_ssl", [True]),
        ("webhook", "timeout", 0),
        ("webhook", "timeout", 61),
        ("webhook", "timeout", 2.5),
        ("webhook", "timeout", True),
        ("webhook", "timeout", MARKED),
        ("webhook", "request_body_preset", MARKED),
        ("webhook", "additional_headers", MARKED),
        ("homeassistant", "verify_ssl", MARKED),
        ("homeassistant", "timeout", {"a": MARKED}),
        ("email", "ignore_tls_error", MARKED),
        ("email", "port", 0),
        ("email", "port", 65536),
        ("email", "port", True),
        ("email", "port", 25.9),
        ("email", "port", {"number": 25, "password": MARKED}),
        ("email", "security", MARKED),
        ("email", "security", {"mode": "ssl", "password": MARKED}),
        ("email", "timeout_seconds", 0),
        ("email", "hostname", ["127.0.0.1", MARKED]),
        ("email", "to_email", [f"{MARKED}@example.test"]),
        ("email", "to_email", MARKED),
        ("email", "to_email", f"a@example.test\n{MARKED}@example.test"),
        ("email", "cc", [f"{MARKED}@example.test"]),
        ("email", "bcc", f"a@example.test\r\nX: {MARKED}"),
        ("email", "custom_subject", f"one\n{MARKED}"),
        ("email", "password", {"a": MARKED}),
    ],
)
async def test_a_value_of_the_wrong_type_is_refused_by_name_alone(
    db: AsyncSession, client: AsyncClient, kind: str, field: str, given: object
) -> None:
    status, answer = await _save(db, client, kind, {**_base(kind), field: given})

    assert status == 422, answer
    assert field in answer
    assert MARKED not in answer


@pytest.mark.parametrize("url", [f"http://h.test:{MARKED}/x", f"http://[{MARKED}/x"])
async def test_a_url_no_client_can_read_is_refused_without_it(
    db: AsyncSession, client: AsyncClient, url: str
) -> None:
    status, answer = await _save(db, client, "webhook", {"post_url": url})

    assert status == 422, answer
    assert MARKED not in answer


@pytest.mark.parametrize("kind", ["webhook", "homeassistant"])
@pytest.mark.parametrize("url", ["https://", "http:///path", "http://:80/x"])
async def test_a_url_with_no_host_is_refused_by_name(
    db: AsyncSession, client: AsyncClient, kind: str, url: str
) -> None:
    status, answer = await _save(db, client, kind, {"post_url": url})

    assert status == 422, answer
    assert "post_url must name a host" in answer
    stored = await NotificationCoreService.deliver(
        kind,
        make_notification_provider().id,
        {"post_url": url},
        notification_context("n"),
        DEFAULT_NETWORK,
        timeout_seconds=2,
    )
    assert stored.retryable is False
    assert "post_url must name a host" in (stored.error or "")


# ── A stored row ────────────────────────────────────────────────────────────


@pytest.fixture
def verified(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """What each HTTP provider asks of the transport's certificate checks."""
    asked: list[object] = []

    def transport(*, verify: object, network: object) -> None:
        asked.append(verify)
        raise ConnectionError

    for module in (webhook, homeassistant):
        monkeypatch.setattr(module, "vetted_transport", transport)
    return asked


@pytest.mark.parametrize("kind", ["webhook", "homeassistant"])
@pytest.mark.parametrize(
    ("stored", "verify"),
    [
        (True, True),
        (False, False),
        ("false", False),
        ("/dev/ptmx", True),
        ("/etc/no-such-file", True),
        (None, True),
    ],
)
async def test_a_stored_verify_ssl_is_never_a_file(
    db: AsyncSession, verified: list[object], kind: str, stored: object, verify: bool
) -> None:
    provider = make_notification_provider(
        provider_type=kind, config={"post_url": HOOK, "verify_ssl": stored}
    )
    outcome = await NotificationCoreService.deliver(
        kind,
        provider.id,
        provider.config,
        notification_context("n"),
        DEFAULT_NETWORK,
        timeout_seconds=2,
    )

    assert verified == [verify]
    assert outcome.error == "ConnectionError"


async def _tls_context(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> ssl.SSLContext:
    contexts: list[ssl.SSLContext] = []

    async def send(message: Any, **sent: Any) -> tuple[dict[str, Any], str]:
        contexts.append(sent["tls_context"])
        return {}, "OK"

    replace_mail_client(monkeypatch, send)
    await _stored("email", config).send(notification_context("n"))
    return contexts[0]


def _stored(kind: str, config: dict[str, Any]) -> BaseNotificationProvider:
    return NotificationRegistry.create_provider(kind, config, DEFAULT_NETWORK)


@pytest.mark.parametrize(
    ("stored", "mode"),
    [
        (False, ssl.CERT_REQUIRED),
        ("false", ssl.CERT_REQUIRED),
        ("maybe", ssl.CERT_REQUIRED),
        ([1], ssl.CERT_REQUIRED),
        (True, ssl.CERT_NONE),
        ("true", ssl.CERT_NONE),
    ],
)
async def test_only_a_stored_yes_turns_mail_certificate_checks_off(
    monkeypatch: pytest.MonkeyPatch, stored: object, mode: ssl.VerifyMode
) -> None:
    context = await _tls_context(monkeypatch, {**EMAIL, "ignore_tls_error": stored})

    assert context.verify_mode == mode


@pytest.mark.parametrize(
    ("stored", "read"), [(120, 60), (2.5, 2), (0, 1), ("abc", 10), (float("nan"), 10)]
)
def test_a_stored_timeout_out_of_range_is_read_within_it(
    stored: object, read: int
) -> None:
    provider = _stored("webhook", {"post_url": HOOK, "timeout": stored})

    assert provider.config["timeout"] == read


@pytest.mark.parametrize("field", ["port", "security"])
def test_a_required_field_is_never_guessed(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        _stored("email", {**EMAIL, field: "nonsense"})
