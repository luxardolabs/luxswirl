"""A notification provider works again once somebody received something through it, and
for no other reason; and an outage would be told only by an alert that covers a check,
through a provider that works."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from app.core import pass_beats
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.enum_model import NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.platform_watch_core_service import PlatformWatchCoreService
from fixtures.alert_scene import FIRST, Wire, make_scene, open_wire
from fixtures.check_runs import api
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.heartbeats import bearer
from fixtures.maintenance import close_window, open_window
from fixtures.outbox import deliver_in
from fixtures.platform import make_platform, minutes_ago, platform_alert
from fixtures.web_client import web_client_as
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

MAIL, HOOK = "mail.example.test", "hook.example.test"
SECRET = "https://hooks.example.test/services/T0/s3cretpath"


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def _no_loops() -> Iterator[None]:
    pass_beats.forget()
    yield
    pass_beats.forget()


async def _fail(db: AsyncSession, alert: Any, provider: Any, **over: Any) -> None:
    db.add(
        NotificationLog(
            **{
                "alert_id": alert.id,
                "notification_provider_id": provider.id,
                "status": NotificationStatus.FAILED,
                "attempts": 5,
                "error_message": "HTTP 401 Unauthorized",
                "sent_at": minutes_ago(30),
                "delivered_at": minutes_ago(30),
                **over,
            }
        )
    )
    await db.flush()


@pytest.mark.parametrize("snoozed", [False, True], ids=["control", "snoozed"])
async def test_snoozing_a_check_does_not_make_its_dead_provider_work(
    db: AsyncSession, wire: Wire, snoozed: bool
) -> None:
    """The outage's send fails three times; somebody snoozes the check. The provider
    is as dead as before, and nothing was sent through it."""
    scene = await make_scene(db)
    platform = await make_platform(db)
    await platform_alert(db, MAIL)
    wire.dead = {FIRST}
    await scene.report(scene.agents[0], utc_now(), False)
    for _ in range(2):
        await db.execute(
            update(NotificationLog)
            .where(NotificationLog.status == NotificationStatus.RETRYING)
            .values(next_attempt_at=minutes_ago(1))
        )
        db.expire_all()
        await deliver_in(db)
    await platform.watch()
    assert wire.told(MAIL) == ["down"]
    if snoozed:
        await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id)
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.status == NotificationStatus.RETRYING)
        .values(next_attempt_at=minutes_ago(1))
    )
    db.expire_all()
    await deliver_in(db)
    trusted = await PlatformHealthCoreService.an_outage_would_be_told(db)
    for passed in (1, 31, 1):
        await platform.watch(passed)
    ends = [c.headline for _, c in wire.got if c.is_recovery]
    assert (ends, trusted) == ([], False)


@pytest.mark.parametrize(
    "case", ["control", "no check", "unknown provider type", "filter matches none"]
)
async def test_an_outage_nobody_would_hear_of_is_not_said_to_be_told(
    db: AsyncSession, case: str
) -> None:
    agent = make_agent()
    alert = make_alert(is_global=case == "filter matches none")
    if case == "filter matches none":
        alert.trigger_config = {
            "on_status": ["error"],
            "check_filters": {"tags": ["nobody-has-this"]},
        }
    provider = make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add_all(
        [
            check,
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    if case in ("control", "unknown provider type"):
        db.add(make_alert_check_mapping(alert_id=alert.id, check_id=check.id))
        await db.flush()
    if case == "unknown provider type":
        await db.execute(
            text("UPDATE notification_providers SET provider_type = 'pigeon'")
        )
        db.expire_all()
    told = await PlatformHealthCoreService.an_outage_would_be_told(db)
    assert told is (case == "control")


async def test_a_failure_stored_by_an_older_release_shows_a_viewer_no_address(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    alert, (_, hook) = await platform_alert(db, MAIL, HOOK)
    await _fail(
        db,
        alert,
        hook,
        error_message=f"Client error '404 Not Found' for url '{SECRET}'",
    )
    seen = {}
    headers = await bearer(db, "viewer")
    async with api() as client:
        for path in ("notification-logs", "alerting", "checks/fleet-health"):
            answer = await client.get(f"/api/v1/admin/{path}", headers=headers)
            assert answer.status_code == 200
            seen[path] = "s3cretpath" in answer.text
    async with web_client_as(db, "viewer") as web:
        seen["log page"] = "s3cretpath" in (await web.get("/notification-logs")).text
        seen["alerting page"] = "s3cretpath" in (await web.get("/alerting")).text
    await platform.watch()
    seen["sent"] = "s3cretpath" in str([c for _, c in wire.got])
    assert [k for k, v in seen.items() if v] == []


@pytest.mark.parametrize(
    "status", [NotificationStatus.RETRYING, NotificationStatus.SENDING]
)
async def test_the_fifth_try_at_a_dead_provider_is_no_proof_that_it_works(
    db: AsyncSession, status: NotificationStatus
) -> None:
    """RETRYING is the control: SENDING is the same row while the worker waits for the
    dead address to answer, up to two minutes."""
    alert, provider = make_alert(is_global=True), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await _fail(db, alert, provider, status=status, attempts=4, delivered_at=None)
    assert not await PlatformHealthCoreService.an_outage_would_be_told(db)


async def test_the_purge_of_an_old_failure_does_not_make_the_provider_work(
    db: AsyncSession, wire: Wire
) -> None:
    platform = await make_platform(db)
    _, _ = await platform_alert(db, MAIL)
    slow = make_alert(trigger_type="threshold", trigger_config={"value": 5.0})
    dead = make_notification_provider(friendly_name="dead")
    db.add_all([slow, dead])
    await db.flush()
    await _fail(
        db,
        slow,
        dead,
        sent_at=minutes_ago(60 * 24 * 89),
        delivered_at=minutes_ago(60 * 24 * 89),
    )
    await platform.watch()
    assert wire.told() == ["down"]
    assert await NotificationLogCRUD.delete_older_than(db, minutes_ago(60 * 24 * 88))
    db.expire_all()
    await platform.watch(1)
    await platform.watch(31)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("held", [False, True], ids=["control", "held once"])
async def test_a_send_that_failed_after_its_window_counts(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    refusal = httpx.HTTPStatusError(
        "no",
        request=httpx.Request("POST", "https://a.example.test"),
        response=httpx.Response(401),
    )

    async def refuse(self: object, context: object) -> bool:
        raise refusal

    monkeypatch.setattr(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send", refuse
    )
    platform = await make_platform(db, container_process_limit=1000)
    _, (provider,) = await platform_alert(db, "mail.example.test")
    provider_id = provider.id
    platform.now = minutes_ago(40)
    platform.agent.container_processes = 900
    platform.agent.last_seen = utc_now()
    await db.flush()
    await PlatformWatchCoreService.observe(db, platform.now - timedelta(minutes=6))
    counts = await PlatformWatchCoreService.observe(db, platform.now)
    for notice in await PlatformWatchCoreService.decide(db, platform.now, counts):
        await PlatformWatchCoreService.record(db, notice, counts)
    if held:
        window = await open_window(db, agents=[platform.agent.id], since=1)
        await deliver_in(db)
        await close_window(db, window)
        await db.execute(
            update(NotificationLog)
            .where(NotificationLog.status == NotificationStatus.PENDING)
            .values(next_attempt_at=minutes_ago(1))
        )
    await deliver_in(db)
    db.expire_all()
    (row,) = await db.scalars(select(NotificationLog))
    assert (row.status, row.attempts) == (NotificationStatus.FAILED, 1)
    provider = await db.get(NotificationProvider, provider_id)
    assert provider is not None
    sends = await PlatformHealthCoreService.sends_of(db, provider)
    assert sends.failing, f"held_by={row.held_by!r} {row.error_message}"
