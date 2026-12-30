"""A down heartbeat's alerts judged again each minute, the first result once it is enabled,
and what stays as it was for the checks agents run."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.background.maintenance_handlers.bulk_check_toggle import handle as toggle
from app.core import rate_limit
from app.core.datetime_utils import utc_now
from app.crud.check_crud import CheckCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.db import worker_session
from app.models.alert_model import Alert
from app.models.check_result_model import CheckResult
from app.models.enum_model import UserRole
from app.models.heartbeat_model import Heartbeat
from app.models.maintenance_job_model import MaintenanceJob
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.schemas.alert_schema import AlertUpdate
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.heartbeat_core_service import (
    HeartbeatCoreService,
    check_heartbeats,
)
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    check_last_execution_time,
    check_success,
    check_up,
)
from fixtures.alert_scene import FIRST, SECOND, Wire, open_wire
from fixtures.factories import (
    make_agent,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
    make_user,
)
from fixtures.heartbeats import (
    DAY,
    HOUR,
    job_call,
    make_heartbeat,
    minute_pass,
    set_calls,
    stored_result,
    watch_all,
)
from fixtures.outbox import decide_in, deliver_committed, deliver_in
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _age_log(db: AsyncSession, by: timedelta) -> None:
    await db.flush()
    await db.execute(
        update(NotificationLog)
        .values(
            sent_at=NotificationLog.sent_at - by,
            delivered_at=NotificationLog.delivered_at - by,
            next_attempt_at=NotificationLog.next_attempt_at - by,
        )
        .execution_options(synchronize_session=False)
    )
    db.expire_all()


async def _toggle(db: AsyncSession, check_id: UUID, *, enabled: bool) -> None:
    done = await CheckCoreService.bulk_set_enabled(
        db, [check_id], enabled=enabled, actor_is_admin=False
    )
    assert done["success_count"] == 1, done
    db.expire_all()


async def _second(db: AsyncSession, **over: Any) -> NotificationProvider:
    alert_id = await db.scalar(select(Alert.id))
    provider = make_notification_provider(
        config={"post_url": f"https://{SECOND}/hook"}, **over
    )
    db.add(provider)
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert_id, notification_provider_id=provider.id
        )
    )
    await db.flush()
    return provider


@pytest.mark.parametrize("dropped", [False, True])
async def test_reminders_go_on_after_retention_drops_the_missed_call(
    db: AsyncSession, wire: Wire, dropped: bool
) -> None:
    """A monthly job, results kept 7 days, an alert told again daily. Eight days into the
    outage the page still says Down (`heartbeats.last_success`); are its reminders
    still sent? The missed call's result still there is the control."""
    await watch_all(db, resend_interval_minutes=1440)
    check_id, _ = await make_heartbeat(db, period_seconds=31 * DAY)
    await stored_result(db, check_id, timedelta(days=8), error="No call")
    await deliver_in(db)
    assert wire.told() == ["down"]
    await _age_log(db, timedelta(days=1, minutes=2))
    if dropped:
        await db.execute(delete(CheckResult).where(CheckResult.check_id == check_id))
    down, _ = await CheckCRUD.list_page_with_health(
        db,
        placement=await AgentAssignmentCoreService.placement(db),
        with_heartbeats=True,
    )
    assert [success for _, success, _, _ in down] == [False]
    assert await minute_pass(db) == []
    await deliver_in(db)
    assert wire.told() == ["down", "down"]


@pytest.mark.parametrize("in_a_row", [1, 3])
async def test_a_missed_nightly_backup_is_told_the_same_day(
    db: AsyncSession, wire: Wire, in_a_row: int
) -> None:
    """alerts.md's own "Any Service Down" alert (global, 3 failures in a row), and one
    nightly job that stops. heartbeats.md: "When no call comes in time, the check goes
    down, and its alerts say so." One failure is the control."""
    await watch_all(
        db, trigger_config={"on_status": ["error"], "consecutive_failures": in_a_row}
    )
    check_id, _ = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    start = utc_now()
    for hours in range(0, 24, 2):
        await minute_pass(db, start + timedelta(hours=hours))
        await deliver_in(db)
    assert wire.told() == ["down"]


TRIGGERS: list[tuple[str, dict[str, Any], int]] = [
    ("status_change", {"on_status": ["error"], "consecutive_failures": 1}, 1),
    ("status_change", {"on_status": ["error", "success"]}, 1),
    ("status_change", {"on_status": ["error"], "consecutive_failures": 2}, 1),
    ("repeated_failure", {"consecutive_failures": 1}, 1),
    ("threshold", {"metric": "latency_ms", "operator": "<", "value": 10}, 0),
    ("ssl_cert_expiry", {"days_thresholds": [30, 7]}, 0),
]


@pytest.mark.parametrize(("trigger", "config", "expected"), TRIGGERS)
@pytest.mark.parametrize("second", ["ok", "dead", "late", "off", "limited"])
async def test_an_hour_of_minutes_tells_each_outage_once(
    db: AsyncSession,
    wire: Wire,
    trigger: str,
    config: dict[str, Any],
    expected: int,
    second: str,
) -> None:
    await watch_all(db, trigger_type=trigger, trigger_config=config)
    over: dict[str, Any] = {"is_enabled": second != "off"}
    if second == "limited":
        over |= {"rate_limit_count": 1, "rate_limit_window_minutes": 60}
    await _second(db, **over)
    if second == "dead":
        wire.dead.add(SECOND)
    if second == "late":
        wire.late.add(SECOND)
    check_id, _ = await make_heartbeat(db)
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=26)
    )
    start = utc_now()
    for minute in range(12):
        await minute_pass(db, start + timedelta(minutes=5 * minute))
        await deliver_in(db)
        await _age_log(db, timedelta(minutes=5))
    assert wire.told(FIRST) == ["down"] * expected
    if second != "late":
        assert len(wire.told(SECOND)) <= expected


@pytest.mark.parametrize("on_its_way", [False, True])
@pytest.mark.parametrize("then", ["good", "fail"])
async def test_the_first_result_once_enabled(
    db: AsyncSession, wire: Wire, on_its_way: bool, then: str
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    if on_its_way:
        wire.dead.add(FIRST)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await deliver_in(db)
    for enabled in (False, True):
        await _toggle(db, check_id, enabled=enabled)
    wire.dead.clear()
    for _ in range(3):
        await HeartbeatCoreService.record_call(
            db, token, job_call(failed=then == "fail")
        )
        await decide_in(db)
        await minute_pass(db)
        await _age_log(db, timedelta(minutes=30))
        for _ in range(3):
            await deliver_in(db)
    downs = 1 if on_its_way or then == "good" else 2
    assert wire.told() == ["down"] * downs + (["up"] if then == "good" else [])


@pytest.mark.parametrize("change", ["toggle", "snooze", "max"])
async def test_an_alert_changed_during_an_outage(
    db: AsyncSession, wire: Wire, change: str
) -> None:
    await watch_all(
        db,
        resend_interval_minutes=5 if change == "max" else None,
        max_resends=2 if change == "max" else None,
    )
    alert_id = await db.scalar(select(Alert.id))
    assert alert_id is not None
    check_id, token = await make_heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await deliver_in(db)
    if change == "toggle":
        for on in (False, True):
            await AlertCoreService.update_alert(
                db, alert_id, AlertUpdate(is_enabled=on)
            )
    elif change == "snooze":
        await AlertCoreService.snooze_alert_check(db, alert_id, check_id, 15)
        await AlertCoreService.unsnooze_alert_check(db, alert_id, check_id)
    db.expire_all()
    for _ in range(12):
        await minute_pass(db)
        await deliver_in(db)
        await _age_log(db, timedelta(minutes=3))
    expected = {"toggle": 2, "snooze": 1, "max": 3}[change]
    assert wire.told() == ["down"] * expected
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await deliver_in(db)
    assert wire.told()[-2:] == ["down", "up"]


async def test_the_job_and_calls_at_once(
    worker_db: async_sessionmaker[AsyncSession],
    wire: Wire,
) -> None:
    """The real job, its own transactions, beside calls and the workers: each change
    of state told once, in turn, and the job fails none."""
    async with worker_db() as db:
        await watch_all(db)
        check_id, token = await make_heartbeat(db)
        await db.commit()

    async def call(failed: bool) -> None:
        async with worker_session() as db:
            await HeartbeatCoreService.record_call(db, token, job_call(failed=failed))

    for turn in range(8):
        counts = await asyncio.gather(
            call(turn % 2 == 0),
            check_heartbeats(),
            deliver_committed(),
            check_heartbeats(),
        )
        assert counts[1]["failed"] == counts[3]["failed"] == 0
        await deliver_committed()
        await check_heartbeats()
        await deliver_committed()
    assert wire.told() == ["down", "up"] * 4


def _shown(gauge: Any, *names: str) -> dict[str, float]:
    return {
        sample.labels["check"]: sample.value
        for metric in gauge.collect()
        for sample in metric.samples
        if sample.labels["check"] in names
    }


async def test_prometheus_follows_two_heartbeats_and_a_namesake(
    db: AsyncSession,
) -> None:
    names = ("hb-a", "hb-b", "hb-c")
    agent = make_agent()
    db.add(agent)
    await db.flush()
    plain = make_check(agent_id=agent.id, display_name="hb-a")
    db.add(plain)
    await db.flush()
    plain_id = plain.id
    MetricsCollectorCoreService.update_check_result(
        make_check_result(check_id=plain.id, agent_id=agent.id), plain, agent
    )
    a, a_token = await make_heartbeat(db, display_name="hb-a")
    b, b_token = await make_heartbeat(db, display_name="hb-b")
    await HeartbeatCoreService.record_call(db, a_token, job_call(failed=True))
    await HeartbeatCoreService.record_call(db, b_token, job_call(failed=False))

    async def scraped(gauge: Any = check_success) -> list[tuple[str, str, float]]:
        await MetricsCollectorCoreService.refresh_agent_status(db)
        return sorted(
            (s.labels["check"], s.labels["type"], s.value)
            for metric in gauge.collect()
            for s in metric.samples
            if s.labels["check"] in names
        )

    assert await scraped() == [
        ("hb-a", "heartbeat", 0.0),
        ("hb-a", "ping", 1.0),
        ("hb-b", "heartbeat", 1.0),
    ]
    # The two swap names between two scrapes.
    for check_id, name in ((a, "hb-c"), (b, "hb-a"), (a, "hb-b")):
        await HeartbeatCoreService.update(
            db, check_id, HeartbeatUpdate(display_name=name)
        )
    db.expire_all()
    swapped = [
        ("hb-a", "heartbeat", 1.0),
        ("hb-a", "ping", 1.0),
        ("hb-b", "heartbeat", 0.0),
    ]
    assert await scraped() == swapped
    assert await scraped() == swapped
    # Another server process took the next call: only the row says so.
    await db.execute(
        update(Heartbeat)
        .where(Heartbeat.check_id == a)
        .values(last_success=True, last_result_at=utc_now() + timedelta(seconds=1))
        .execution_options(synchronize_session=False)
    )
    assert (await scraped())[-1] == ("hb-b", "heartbeat", 1.0)
    await _toggle(db, a, enabled=False)
    assert await scraped() == swapped[:2]
    assert len(await scraped(check_up)) == 2
    assert set(_shown(check_last_execution_time, *names)) == {"hb-a"}
    await _toggle(db, a, enabled=True)
    assert await scraped() == swapped[:2]
    await CheckCoreService.bulk_delete(db, [b], actor_is_admin=False)
    db.expire_all()
    assert await scraped() == swapped[1:2]
    rows = await CheckCRUD.list_series_names(db)
    assert sorted(row.check_id for row in rows) == sorted([a, plain_id])


async def test_a_bulk_enable_job_waits_for_a_heartbeat_afresh(db: AsyncSession) -> None:
    owner = make_user(role="editor")
    db.add(owner)
    check_id, _ = await make_heartbeat(db, enabled=False)
    await set_calls(db, check_id, due=-timedelta(days=3), called=-timedelta(days=4))
    job = MaintenanceJob(
        kind="bulk_check_toggle",
        params={
            "action": "enable",
            "check_ids": [str(check_id)],
            "actor_is_admin": False,
        },
        owner_id=owner.id,
    )
    db.add(job)
    await db.flush()
    await toggle(db, job)
    db.expire_all()
    row = await HeartbeatCRUD.get(db, check_id)
    assert row is not None
    assert row.due_at > utc_now() + timedelta(hours=24)
    assert await minute_pass(db) == []


@pytest.mark.parametrize("hours_before", [23.5, 24.5])
@pytest.mark.parametrize("hours", [1, 48])
async def test_an_ordinary_outage_goes_on_while_its_agent_is_off(
    db: AsyncSession, hours: int, hours_before: float
) -> None:
    """An hourly check whose agent was off for a day, and failed before that and after:
    one outage, whether the hours asked for hold both failures or the last."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, interval_seconds=HOUR)
    db.add(check)
    await db.flush()
    now = utc_now()
    inside = now - timedelta(minutes=30)
    before = now - timedelta(hours=1 + hours_before)
    for at in (before, inside):
        db.add(
            make_check_result(
                check_id=check.id, agent_id=agent.id, success=False, timestamp=at
            )
        )
    await db.flush()
    found = await InsightCoreService.what_happened(db, UserRole.ADMIN, hours, limit=10)
    (outage,) = found.outages
    assert abs(outage.started_at - before) < timedelta(seconds=1)


async def test_what_happened_counts_the_notice_of_an_outage_after_enabling(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await deliver_in(db)
    for enabled in (False, True):
        await _toggle(db, check_id, enabled=enabled)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await deliver_in(db)
    assert wire.told() == ["down", "down"]
    found = await InsightCoreService.what_happened(db, UserRole.ADMIN, 1, limit=10)
    assert [(o.check_id, o.told) for o in found.outages] == [(check_id, True)]
