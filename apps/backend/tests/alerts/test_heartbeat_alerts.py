"""A missed call is told as any outage is, once, and the next call as its recovery."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.target_origin import target_origin
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.heartbeat_model import HEARTBEAT_TARGET
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.services.core.heartbeat_core_service import (
    HeartbeatCoreService,
)
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
    registry,
)
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import (
    make_alert,
    make_alert_notification_mapping,
    make_notification_provider,
)
from fixtures.heartbeats import job_call
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _watch(db: AsyncSession, trigger: str) -> None:
    alert = make_alert(
        name=trigger, trigger_type=trigger, is_global=True, notify_on_recovery=True
    )
    provider = make_notification_provider(
        config={"post_url": "https://example.test/hook"}
    )
    db.add_all([alert, provider])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=provider.id
        )
    )
    await db.flush()


async def _nightly(db: AsyncSession) -> tuple[UUID, str]:
    check, token = await HeartbeatCoreService.create(
        db, HeartbeatCreate(display_name="nightly", period_seconds=86_400)
    )
    return check.id, token


async def _minute(db: AsyncSession) -> int:
    """One run of the minute job, then of the two alert workers."""
    now = utc_now()
    missed = 0
    for check_id in await HeartbeatCoreService.overdue(
        db, now, started_at=now - timedelta(days=9)
    ):
        missed += await HeartbeatCoreService.record_missed(db, check_id, now)
    await decide_in(db)
    await deliver_in(db)
    return missed


async def test_a_missed_call_is_told_once_and_the_next_call_ends_it(
    db: AsyncSession, wire: Wire
) -> None:
    await _watch(db, "status_change")
    check_id, token = await _nightly(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await _minute(db)
    assert wire.told() == []

    ago = utc_now() - timedelta(hours=26)
    await HeartbeatCRUD.move_deadline(db, check_id, utc_now(), ago)
    assert await _minute(db) == 1
    assert await _minute(db) == 0
    assert wire.told() == ["down"]
    assert wire.got[0][1].error_message == "No call for 26 h, expected every 24 h"

    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await _minute(db)
    assert wire.told() == ["down", "up"]


async def test_a_failed_run_is_told_at_once(db: AsyncSession, wire: Wire) -> None:
    await _watch(db, "status_change")
    _, token = await _nightly(db)

    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await _minute(db)

    assert wire.told() == ["down"]


async def test_silence_alerts_leave_it_to_its_own_deadline(
    db: AsyncSession, wire: Wire
) -> None:
    for trigger in ("no_data", "agent_offline"):
        await _watch(db, trigger)
    await _nightly(db)

    counts = await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)

    assert (counts.alerts, counts.failed) == (2, 0)
    assert wire.got == []


async def test_a_scrape_keeps_its_figures_and_shows_no_agent(
    db: AsyncSession,
) -> None:
    check_id, token = await _nightly(db)
    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))

    await MetricsCollectorCoreService.refresh_agent_status(db)

    labels = {
        "agent": "LuxSwirl server",
        "check": "nightly",
        "type": "heartbeat",
        "target": target_origin(HEARTBEAT_TARGET),
    }
    assert registry.get_sample_value("luxswirl_check_success", labels) == 1.0
    assert (
        registry.get_sample_value("luxswirl_agent_up", {"agent": labels["agent"]})
        is None
    )
    assert check_id
