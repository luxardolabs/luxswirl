"""A test send can carry a check's own data, and every kind of provider says that it is
a test: an automation that acts on an outage can tell the two apart."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from app.notifications.providers.base import NotificationContext
from app.notifications.providers.email import EmailNotificationProvider
from app.notifications.providers.homeassistant import HomeAssistantNotificationProvider
from app.notifications.providers.webhook import WebhookNotificationProvider
from app.services.core import notification_core_service
from fixtures.factories import (
    make_check_result,
    make_notification_provider,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TOOL = "test_notification_provider"


@pytest.fixture
def sent(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """What a webhook send was given, nothing sent; the send reads the test's rows."""
    contexts: list[NotificationContext] = []

    async def _send(self: object, context: NotificationContext) -> bool:
        contexts.append(context)
        return True

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield db

    monkeypatch.setattr(WebhookNotificationProvider, "send", _send)
    monkeypatch.setattr(notification_core_service, "worker_session", _session)
    yield contexts


async def _provider(db: AsyncSession) -> str:
    provider = make_notification_provider()
    db.add(provider)
    await db.flush()
    return str(provider.id)


async def test_a_test_send_carries_the_checks_own_result(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    provider_id = await _provider(db)
    agent, check = await setup_agent_with_check(
        db,
        check_type="http",
        display_name="Shop front",
        target="https://user:S3cret@shop.test/health",
    )
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=False,
            latency_ms=31.0,
            error="GET https://user:S3cret@shop.test/health refused",
        )
    )
    await db.flush()
    names = {agent.hostname, agent.agent_name}
    token = (
        await make_mcp_token(db, "editor", ["notifications:write", "checks:read"])
    )[1]

    async with mcp_client(token) as mcp:
        result = await mcp.call(
            TOOL, {"provider_id": provider_id, "check_id": str(check.id)}
        )

    assert result == {"success": True, "error": None}
    (context,) = sent
    assert context.is_test is True
    assert (context.check_name, context.check_type) == ("Shop front", "http")
    assert (context.status, context.success, context.latency_ms) == (
        "error",
        False,
        31.0,
    )
    assert context.agent_name in names
    assert "S3cret" not in f"{context.target}{context.error_message}"


async def test_a_check_with_no_result_or_none_at_all_is_said(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    provider_id = await _provider(db)
    _, check = await setup_agent_with_check(db)
    check_id = str(check.id)
    token = (await make_mcp_token(db, "editor", ["*"]))[1]

    async with mcp_client(token) as mcp:
        silent = await mcp.refused(
            TOOL, {"provider_id": provider_id, "check_id": check_id}
        )
        unknown = await mcp.refused(
            TOOL, {"provider_id": provider_id, "check_id": str(uuid4())}
        )

    assert "no result" in silent
    assert "not found" in unknown.lower()
    assert sent == []


async def test_naming_a_check_needs_the_checks_scope(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    provider_id = await _provider(db)
    _, check = await setup_agent_with_check(db)
    check_id = str(check.id)
    token = (await make_mcp_token(db, "editor", ["notifications:write"]))[1]

    async with mcp_client(token) as mcp:
        refused = await mcp.refused(
            TOOL, {"provider_id": provider_id, "check_id": check_id}
        )
        assert sent == []
        plain = await mcp.call(TOOL, {"provider_id": provider_id})

    assert "checks:read" in refused
    assert plain["success"] is True
    assert [context.is_test for context in sent] == [True]


def _context(*, is_test: bool) -> NotificationContext:
    return NotificationContext(
        check_name="Shop front",
        check_type="http",
        target="https://shop.test",
        agent_id=None,
        status="error",
        is_test=is_test,
    )


@pytest.mark.parametrize("is_test", [True, False])
def test_every_provider_marks_a_test(is_test: bool) -> None:
    context = _context(is_test=is_test)
    email = EmailNotificationProvider(
        {
            "hostname": "mail.test",
            "port": 25,
            "security": "none",
            "from_email": "a@shop.test",
            "to_email": "b@shop.test",
            "custom_subject": "{{NAME}} changed",
        }
    )._build_message(context)
    html = email.get_body(("html",))
    text = email.get_body(("plain",))
    assert html is not None and text is not None
    home = HomeAssistantNotificationProvider._build_ha_payload(context)

    assert WebhookNotificationProvider._build_payload(context)["is_test"] is is_test
    assert home["data"]["is_test"] is is_test
    assert home["msg"].startswith("TEST: ") is is_test
    assert (email["Subject"] == "[TEST] Shop front changed") is is_test
    assert ("test notification" in text.get_content()) is is_test
    assert ("test notification" in html.get_content()) is is_test
