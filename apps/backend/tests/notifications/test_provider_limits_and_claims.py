"""One provider's settings never stop another's deliveries.

A rate limit is bounded when it is saved, a longer window stored before that is
read as the longest allowed, and a queued row that cannot be judged or claimed
ends failed alone, whatever is wrong with its provider or alert.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.background.notification_delivery_worker import DeliveryPool
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.db import worker_session
from app.main import app
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.services.core.notification_core_service import NotificationCoreService
from fixtures.factories import (
    make_alert,
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.mcp_client import make_mcp_token
from fixtures.outbox import deliver_in
from fixtures.outbox_hooks import (
    WebhookHooks,
    alert_with,
    notification_context,
    queue_for,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PROVIDERS = "/api/v1/admin/notification-providers"
MINE = "http://127.0.0.1/mine"
GOOD = "http://127.0.0.1/good"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _deliver() -> list[str]:
    """Three passes of the delivery worker, and what each one raised."""
    crashes: list[str] = []
    pool = DeliveryPool(worker_session)
    for _ in range(3):
        try:
            await pool.fill()
            await pool.settle(timeout=1)
        except Exception as e:
            crashes.append(f"{type(e).__name__}: {str(e)[:120]}")
    return crashes


@pytest.mark.parametrize(
    ("limit", "status"),
    [
        ({"rate_limit_count": 5, "rate_limit_window_minutes": 60}, 201),
        ({"rate_limit_count": 2**31 - 1, "rate_limit_window_minutes": 525_600}, 201),
        ({"rate_limit_count": 1, "rate_limit_window_minutes": 525_601}, 422),
        ({"rate_limit_count": 1, "rate_limit_window_minutes": 1_500_000_000}, 422),
        ({"rate_limit_count": 2**31}, 422),
        ({"rate_limit_window_minutes": 2**31}, 422),
    ],
)
async def test_a_rate_limit_no_window_or_column_holds_is_refused(
    db: AsyncSession, client: AsyncClient, limit: dict[str, int], status: int
) -> None:
    provider = make_notification_provider()
    db.add(provider)
    await db.flush()
    _, token = await make_mcp_token(db, "editor", ["*"])
    bearer = {"Authorization": f"Bearer {token}"}

    made = await client.post(
        PROVIDERS,
        headers=bearer,
        json={
            "provider_type": "webhook",
            "friendly_name": "w",
            "config": {"post_url": MINE},
            **limit,
        },
    )
    changed = await client.patch(
        f"{PROVIDERS}/{provider.id}", headers=bearer, json=limit
    )

    assert (made.status_code, changed.status_code) == (
        status,
        200 if status == 201 else status,
    ), (made.text, changed.text)


async def test_a_longer_window_already_stored_still_limits(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook = WebhookHooks()
    hook.install(monkeypatch)
    mine = make_notification_provider(
        config={"post_url": MINE},
        rate_limit_count=1,
        rate_limit_window_minutes=1_500_000_000,
    )
    good = make_notification_provider(config={"post_url": GOOD})
    mine_id, good_id = mine.id, good.id
    my_alert = await alert_with(worker_db, [mine])
    good_alert = await alert_with(worker_db, [good])
    await queue_for(worker_db, my_alert, [mine_id], "first")
    await queue_for(worker_db, my_alert, [mine_id], "second")
    await queue_for(worker_db, good_alert, [good_id], "good")

    crashes = await _deliver()

    assert crashes == []
    assert (hook.to(MINE), hook.to(GOOD)) == (["first"], ["good"])


# :p is the damaged provider, :a its alert.
_DAMAGE = {
    "provider-type": "UPDATE notification_providers SET provider_type = 'pager'"
    " WHERE id = :p AND CAST(:a AS uuid) IS NOT NULL",
    "config-null": "UPDATE notification_providers SET config = 'null'"
    " WHERE id = :p AND CAST(:a AS uuid) IS NOT NULL",
    "config-list": "UPDATE notification_providers SET config = '[1]'"
    " WHERE id = :p AND CAST(:a AS uuid) IS NOT NULL",
    "trigger-type": "UPDATE alerts SET trigger_type = 'later'"
    " WHERE id = :a AND CAST(:p AS uuid) IS NOT NULL",
}


@pytest.mark.parametrize("damage", _DAMAGE)
async def test_a_row_this_release_cannot_read_never_stops_the_rest(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    hook = WebhookHooks()
    hook.install(monkeypatch)
    mine = make_notification_provider(config={"post_url": MINE})
    good = make_notification_provider(config={"post_url": GOOD})
    mine_id, good_id = mine.id, good.id
    my_alert = await alert_with(worker_db, [mine])
    good_alert = await alert_with(worker_db, [good])
    (log_id,) = await queue_for(worker_db, my_alert, [mine_id], "mine")
    await queue_for(worker_db, good_alert, [good_id], "good")
    async with worker_db() as s:
        await s.execute(text(_DAMAGE[damage]), {"p": mine_id, "a": my_alert})
        await s.commit()

    crashes = await _deliver()

    assert (hook.to(GOOD), crashes) == (["good"], [])
    async with worker_db() as s:
        status = await s.scalar(
            select(NotificationLog.status).where(NotificationLog.id == log_id)
        )
    # An alert's trigger type decides nothing about a notification already decided.
    assert status == ("sent" if damage == "trigger-type" else "failed")


async def test_a_judgement_that_raises_ends_its_row_failed(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any error but the database's is that row's alone; the database's leaves
    every row as it was, for the next pass."""
    hook = WebhookHooks()
    hook.install(monkeypatch)
    mine = make_notification_provider(
        config={"post_url": MINE}, rate_limit_count=1, rate_limit_window_minutes=1
    )
    good = make_notification_provider(config={"post_url": GOOD})
    mine_id, good_id = mine.id, good.id
    my_alert = await alert_with(worker_db, [mine])
    good_alert = await alert_with(worker_db, [good])
    (log_id,) = await queue_for(worker_db, my_alert, [mine_id], "mine")
    await queue_for(worker_db, good_alert, [good_id], "good")
    real = NotificationCoreService.check_rate_limit

    def failing(error: Exception) -> Any:
        async def check(db: Any, provider: NotificationProvider, **kw: Any) -> Any:
            if provider.id == mine_id:
                raise error
            return await real(db, provider, **kw)

        return staticmethod(check)

    lost = DBAPIError("SELECT", {}, Exception("gone"))
    monkeypatch.setattr(NotificationCoreService, "check_rate_limit", failing(lost))
    assert len(await _deliver()) == 3
    async with worker_db() as s:
        row = await s.get(NotificationLog, log_id)
        assert row.status == "pending"

    odd = failing(OverflowError("days=1; must have magnitude <= 999999999"))
    monkeypatch.setattr(NotificationCoreService, "check_rate_limit", odd)
    assert await _deliver() == []
    assert hook.to(GOOD) == ["good"]
    async with worker_db() as s:
        row = await s.get(NotificationLog, log_id)
        assert (row.status, row.error_message) == ("failed", "Could not be prepared")


async def test_a_limited_provider_keeps_sending_its_limit_each_window(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two an hour, one queued every 20 minutes for 10 hours: what was held back
    does not count against what may be sent."""
    hook = WebhookHooks()
    hook.install(monkeypatch)
    provider = make_notification_provider(
        config={"post_url": MINE}, rate_limit_count=2, rate_limit_window_minutes=60
    )
    alert = make_alert()
    db.add_all([provider, alert])
    await db.flush()
    await _attach(db, alert.id, provider.id)
    sent_at: list[int] = []
    for minute in range(0, 600, 20):
        before = len(hook.sent)
        await NotificationCoreService.queue_notifications(
            db,
            [provider.id],
            notification_context(f"c{minute}"),
            alert_id=alert.id,
            check_result_id=None,
            check_result_timestamp=None,
        )
        await deliver_in(db, now=utc_now() + timedelta(minutes=minute))
        sent_at += [minute] * (len(hook.sent) - before)

    assert all(sum(t - 60 < m <= t for m in sent_at) <= 2 for t in range(600)), sent_at
    assert [m for m in sent_at if m >= 540], sent_at


async def _attach(db: AsyncSession, alert_id: Any, provider_id: Any) -> None:
    db.add(
        make_alert_notification_mapping(
            alert_id=alert_id, notification_provider_id=provider_id
        )
    )
    await db.flush()


@pytest.mark.parametrize("field", ["resend_interval_minutes", "max_resends"])
@pytest.mark.parametrize(("value", "status"), [(2**31 - 1, 201), (2**31, 422)])
async def test_an_alert_number_no_column_holds_is_refused(
    db: AsyncSession, client: AsyncClient, field: str, value: int, status: int
) -> None:
    alert = make_alert()
    db.add(alert)
    await db.flush()
    _, token = await make_mcp_token(db, "editor", ["*"])
    bearer = {"Authorization": f"Bearer {token}"}

    made = await client.post(
        "/api/v1/admin/alerts",
        headers=bearer,
        json={
            "name": "a",
            "trigger_type": "status_change",
            "trigger_config": {},
            field: value,
        },
    )
    changed = await client.patch(
        f"/api/v1/admin/alerts/{alert.id}", headers=bearer, json={field: value}
    )

    assert (made.status_code, changed.status_code) == (
        status,
        200 if status == 201 else status,
    ), (made.text, changed.text)
