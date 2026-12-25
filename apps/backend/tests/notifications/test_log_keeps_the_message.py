"""The notification log says what each notification said, after it was sent or held back.
Nobody reads a path there, and none is stored: it can be a token, and the row is kept,
unencrypted, as long as the log."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.services.core.notification_core_service import (
    check_notification,
    notification_payload,
)
from fixtures.factories import (
    make_alert,
    make_alert_check_mapping,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outbox import queue_and_deliver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PATH_SECRET = "hook-path-token"
ORIGIN = "https://shop.test"
TARGET = f"https://shop.test/{PATH_SECRET}/health"
SEND = "app.notifications.providers.webhook.WebhookNotificationProvider.send"


async def _sent(self: object, context: NotificationContext) -> bool:
    return True


async def _delivered(
    db: AsyncSession, *, enabled: bool = True, **check_fields: Any
) -> UUID:
    """A notification about a check, taken through delivery; the check's id."""
    agent, check = await setup_agent_with_check(db, target=TARGET, **check_fields)
    agent.agent_name = "edge-1"
    alert = make_alert()
    provider = make_notification_provider(is_enabled=enabled)
    db.add_all([alert, provider])
    await db.flush()
    db.add(make_alert_check_mapping(alert_id=alert.id, check_id=check.id))
    await db.flush()
    check_id: UUID = check.id
    failed = make_check_result(
        check_id=check_id,
        agent_id=agent.id,
        success=False,
        latency_ms=12.0,
        error=f"GET {TARGET} refused",
    )
    db.add(failed)
    await db.flush()
    await db.refresh(failed, ["agent"])
    context = check_notification(check, failed)
    with patch(SEND, _sent):
        await queue_and_deliver(
            db, [provider.id], context, alert_id=alert.id, check_id=check_id
        )
    return check_id


async def _log(db: AsyncSession, role: str) -> dict[str, Any]:
    token = (await make_mcp_token(db, role, ["notifications:read"]))[1]
    async with mcp_client(token) as mcp:
        (row,) = (await mcp.call("list_notification_logs"))["items"]
    entry: dict[str, Any] = row
    return entry


async def test_a_sent_notification_says_what_it_said(db: AsyncSession) -> None:
    await _delivered(db, display_name="Shop front")

    row = await _log(db, "editor")

    assert row["status"] == "sent"
    message = row["message"]
    assert message["headline"] == f"Shop front is DOWN: GET {ORIGIN}/... refused"
    assert (message["status"], message["is_recovery"]) == ("DOWN", False)
    assert (message["agent_name"], message["latency_ms"]) == ("edge-1", 12.0)
    assert message["target"] == ORIGIN


async def test_one_held_back_says_what_it_would_have_said(db: AsyncSession) -> None:
    await _delivered(db, enabled=False)

    row = await _log(db, "editor")

    assert row["status"] == "suppressed"
    assert row["message"]["status"] == "DOWN"


async def test_no_path_of_the_target_is_kept(db: AsyncSession) -> None:
    await _delivered(db)

    stored = await db.scalar(select(NotificationLog.payload))

    assert stored is not None and stored["target"] == ORIGIN
    assert PATH_SECRET not in str(stored)
    message = (await _log(db, "viewer"))["message"]
    assert (message["error"], message["target"]) == (
        f"GET {ORIGIN}/... refused",
        ORIGIN,
    )


async def test_a_viewer_reads_a_synthetic_runs_failure_by_its_type(
    db: AsyncSession,
) -> None:
    await _delivered(db, check_type="synthetic")

    row = await _log(db, "viewer")

    assert row["message"]["error"] == "Synthetic check failed"
    assert PATH_SECRET not in str(row)


async def test_a_viewer_reads_an_older_releases_error_as_a_failure(
    db: AsyncSession,
) -> None:
    """One queued before the message said what a viewer may read of its error."""
    alert, provider = make_alert(), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    queued = notification_payload(
        NotificationContext(
            check_name="web",
            check_type="json",
            target=TARGET,
            agent_id=None,
            status="error",
            error_message="Value 'body-text' does not equal expected 'ok'",
        )
    )
    del queued["viewer_error"], queued["is_test"]
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=uuid4(),
            check_result_timestamp=None,
            payload=queued,
        )
    )
    await db.flush()

    assert (await _log(db, "viewer"))["message"]["headline"] == (
        "web is DOWN: Check failed"
    )
    assert "body-text" in (await _log(db, "editor"))["message"]["headline"]


@pytest.mark.parametrize("payload", [None, {"written": "by another release"}])
async def test_a_row_whose_message_is_not_kept_has_none(
    db: AsyncSession, payload: dict[str, Any] | None
) -> None:
    alert = make_alert()
    provider = make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    row: NotificationLog = make_notification_log(
        alert_id=alert.id,
        notification_provider_id=provider.id,
        check_result_id=uuid4(),
        check_result_timestamp=None,
        payload=payload,
    )
    db.add(row)
    await db.flush()

    assert (await _log(db, "editor"))["message"] is None
