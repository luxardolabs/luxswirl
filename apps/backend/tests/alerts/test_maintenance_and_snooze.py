"""A snooze that is on as a maintenance window closes: what the window held is judged
once the snooze is over, and the check's other alerts meanwhile as ever."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_result_model import CheckResult
from app.models.maintenance_window_model import MaintenanceHold
from app.models.notification_log_model import NotificationLog
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import (
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
)
from fixtures.heartbeats import (
    make_heartbeat,
    minute_pass,
    set_calls,
    stored_result,
    watch_all,
)
from fixtures.maintenance import close_window, holds, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _run(scene: Scene, ago: float, ok: bool, who: Any = None) -> None:
    at = utc_now() - timedelta(minutes=ago)
    await scene.report(who or scene.agents[0], at, ok)


async def _snooze_over(db: AsyncSession) -> None:
    await db.execute(
        update(AlertCheckMapping).values(snoozed_until=utc_now() - timedelta(seconds=1))
    )


@pytest.mark.parametrize("reports_under_it", [False, True])
@pytest.mark.parametrize("recoveries", [False, True])
async def test_the_end_inside_is_told_once_the_snooze_is_over(
    db: AsyncSession, wire: Wire, reports_under_it: bool, recoveries: bool
) -> None:
    scene = await make_scene(db, alert={"notify_on_recovery": recoveries})
    await _run(scene, 65, False)
    assert wire.told() == ["down"]
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, True)
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 15)
    await close_window(db, window)
    if reports_under_it:
        await _run(scene, 0.5, True)
    await release_in(db)
    assert wire.told() == ["down"]
    await _snooze_over(db)
    await release_in(db)
    assert wire.told() == ["down", *(["up"] if recoveries else [])]
    assert await holds(db, still=True) == []


@pytest.mark.parametrize("goes_on", [False, True])
async def test_an_outage_begun_inside_is_told_after_it_if_it_goes_on(
    db: AsyncSession, wire: Wire, goes_on: bool
) -> None:
    scene = await make_scene(db)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, False)
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 15)
    await close_window(db, window)
    await release_in(db)
    await _run(scene, 0.4, goes_on is False)
    assert wire.told() == []
    await _snooze_over(db)
    await release_in(db)
    assert wire.told() == (["down"] if goes_on else [])
    assert await holds(db, still=True) == []


async def test_one_ended_inside_and_another_begun_are_both_told(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await _run(scene, 65, False)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, True)
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 15)
    await close_window(db, window)
    await _run(scene, 0.5, False)
    await release_in(db)
    assert wire.told() == ["down"]
    await _snooze_over(db)
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]


async def _second_alert(scene: Scene, **over: Any) -> Alert:
    """Another alert on the scene's check, at its provider."""
    alert = make_alert(**{"resend_interval_minutes": None, **over})
    scene.db.add(alert)
    await scene.db.flush()
    scene.db.add_all(
        [
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=scene.provider.id
            ),
            make_alert_check_mapping(alert_id=alert.id, check_id=scene.check.id),
        ]
    )
    await scene.db.flush()
    return alert


async def _rows_of(db: AsyncSession, alert: Alert) -> list[str | None]:
    return list(
        await db.scalars(
            select(NotificationLog.notification_hash)
            .where(NotificationLog.alert_id == alert.id)
            .order_by(NotificationLog.decision_seq)
        )
    )


async def test_the_checks_other_alert_does_not_wait_for_the_snooze(
    db: AsyncSession, wire: Wire
) -> None:
    """One of two agents fails, seen by both alerts; one alert is snoozed. The other
    tells the outage at the window's end, and its end as it comes."""
    scene = await make_scene(db, agents=2, mode="replicate")
    other = await _second_alert(scene)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, False)
    await _run(scene, 29, True, scene.agents[1])
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 60)
    await close_window(db, window)
    await release_in(db)
    assert await _rows_of(db, other) == ["status:down"]
    await _run(scene, 0.5, True, scene.agents[1])
    assert await _rows_of(db, other) == ["status:down"]
    await _run(scene, 0.3, True)
    assert await _rows_of(db, other) == ["status:down", "status:up"]
    assert await _rows_of(db, scene.alert) == []
    still = await db.scalars(
        select(MaintenanceHold.alert_id).where(MaintenanceHold.released_at.is_(None))
    )
    assert list(still) == [scene.alert.id]


async def test_a_heartbeats_other_alert_still_reminds(
    db: AsyncSession, wire: Wire
) -> None:
    check_id, _ = await make_heartbeat(db, period_seconds=3600, grace_seconds=60)
    await watch_all(db, resend_interval_minutes=5)
    await stored_result(db, check_id, timedelta(minutes=30), error="failed")
    await set_calls(db, check_id, due=timedelta(minutes=-60), called=None)
    window = await open_window(db, checks=[check_id])
    await deliver_in(db)
    assert await holds(db, still=True) == ["patch night"]
    quiet = make_alert(resend_interval_minutes=None)
    db.add(quiet)
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(
                alert_id=quiet.id,
                check_id=check_id,
                snoozed_until=utc_now() + timedelta(hours=1),
            ),
            MaintenanceHold(
                alert_id=quiet.id,
                check_id=check_id,
                window_id=window.id,
                window_name=window.name,
                since=utc_now() - timedelta(minutes=30),
            ),
        ]
    )
    await db.flush()
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down"]
    await db.execute(
        update(NotificationLog).values(
            sent_at=utc_now() - timedelta(minutes=10),
            delivered_at=utc_now() - timedelta(minutes=10),
        )
    )
    db.expire_all()
    await minute_pass(db)
    await deliver_in(db)
    assert wire.told() == ["down", "down"]


async def test_nothing_is_judged_over_and_over_meanwhile(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, False)
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 60)
    await close_window(db, window)
    await release_in(db)
    assert await AlertDecisionCoreService.checks_released(db) == []


async def _silence_scene(db: AsyncSession) -> Scene:
    scene = await make_scene(
        db,
        alert={"trigger_type": "no_data", "trigger_config": {}},
        interval_seconds=60,
    )
    now = utc_now()
    scene.agents[0].last_seen = now
    scene.check.created_at = now - timedelta(days=2)
    await db.flush()
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    return scene


@pytest.mark.parametrize("silent_again", [False, True])
async def test_a_silence_over_inside_is_told_once_the_snooze_is_over(
    db: AsyncSession, wire: Wire, silent_again: bool
) -> None:
    scene = await _silence_scene(db)
    assert wire.told() == ["down"]
    await scene.age_log(65)
    window = await open_window(db, checks=[scene.check.id])
    await scene.store(scene.agents[0], utc_now() - timedelta(seconds=20), True)
    await SilenceAlertCoreService.evaluate(db)
    assert await holds(db, still=True) == ["patch night"]
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 15)
    # Each pass of the job has a session of its own, which reads the snooze.
    for mapping in await db.scalars(
        select(AlertCheckMapping).execution_options(populate_existing=True)
    ):
        assert mapping.snoozed_until is not None
    await close_window(db, window)
    if silent_again:
        await scene.age_results(30)
        db.expire_all()
    for _ in range(3):
        await SilenceAlertCoreService.evaluate(db)
        await release_in(db)
    assert wire.told() == ["down"]
    await _snooze_over(db)
    for _ in range(2):
        await SilenceAlertCoreService.evaluate(db)
        await deliver_in(db)
    assert wire.told() == ["down", "up", *(["down"] if silent_again else [])]
    assert await holds(db, still=True) == []


async def test_results_age_into_the_day_before(db: AsyncSession, wire: Wire) -> None:
    """What the scene ages crosses midnight whatever the hour the suite runs at."""
    scene = await _silence_scene(db)
    midnight = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    await scene.store(scene.agents[0], midnight, True)
    await scene.age_results(30)
    assert list(await db.scalars(select(CheckResult.timestamp))) == [
        midnight - timedelta(minutes=30)
    ]
