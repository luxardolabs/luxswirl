"""An alert changed or switched on again: what it told of before never hides an
outage it finds, and an outage it goes on watching is told once, its end too."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.models.alert_model import Alert
from app.models.enum_model import AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import (
    make_check,
    make_check_result,
)
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

STATUS = {"on_status": ["error"], "consecutive_failures": 1}
CONFIGS: dict[str, dict[str, Any]] = {
    "status_change": STATUS,
    "repeated_failure": STATUS,
    "threshold": {"metric": "latency_ms", "operator": ">", "value": 1000},
    "no_data": {"missed_intervals": 3},
    "agent_offline": {"missed_intervals": 3},
    "ssl_cert_expiry": {"days_thresholds": [30]},
}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _alert_scene(db: AsyncSession, trigger: str, **alert: Any) -> Scene:
    return await make_scene(
        db,
        alert={"trigger_type": trigger, "trigger_config": CONFIGS[trigger], **alert},
    )


async def _change(scene: Scene, **change: Any) -> None:
    alert_id = scene.alert.id
    await AlertCoreService.update_alert(scene.db, alert_id, AlertUpdate(**change))
    # The workers read the alert as stored, not the copy this session holds.
    await scene.db.get(Alert, alert_id, populate_existing=True)


async def _to(scene: Scene, trigger: str) -> None:
    await _change(
        scene,
        trigger_type=AlertTriggerType(trigger),
        trigger_config=CONFIGS[trigger],
    )


def _at(minute: int) -> datetime:
    return utc_now().replace(second=0, microsecond=0) - timedelta(minutes=50 - minute)


async def _run(scene: Scene, first: int, *oks: bool) -> None:
    for n, ok in enumerate(oks):
        await scene.report(scene.agents[0], _at(first + n), ok)


# ── the trigger type changed ─────────────────────────────────────────────────


@pytest.mark.parametrize("trigger", ["status_change", "repeated_failure"])
async def test_an_outage_after_a_trigger_changed_and_changed_back_is_told(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await _alert_scene(db, trigger)
    await _run(scene, 0, False)
    await _to(scene, "threshold")
    await _run(scene, 1, True)
    await _to(scene, trigger)
    await _run(scene, 2, False, False, True)

    assert wire.told() == ["down", "down", "up"]


@pytest.mark.parametrize(
    ("trigger", "other"),
    [("status_change", "repeated_failure"), ("repeated_failure", "status_change")],
)
@pytest.mark.parametrize("recovers", [True, False], ids=["told-end", "untold-end"])
async def test_an_outage_goes_on_through_a_change_to_the_same_trigger(
    db: AsyncSession, wire: Wire, trigger: str, other: str, recovers: bool
) -> None:
    """Told once, its end too, and the next outage is a new one."""
    scene = await _alert_scene(db, trigger, notify_on_recovery=recovers)
    await _run(scene, 0, False)
    await _to(scene, other)
    await _run(scene, 1, False, True, False)

    assert wire.told() == (["down", "up", "down"] if recovers else ["down", "down"])


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.parametrize("other", ["repeated_failure", "threshold"])
async def test_a_recovery_awaiting_delivery_outlasts_a_trigger_change(
    db: AsyncSession, wire: Wire, other: str, told: bool
) -> None:
    """The outage it ends is judged by its own state: told, or known to nobody."""
    scene = await _alert_scene(db, "status_change")
    await scene.store(scene.agents[0], _at(0), False)
    await decide_in(db)
    if not told:
        (outage,) = (await db.scalars(select(NotificationLog))).all()
    await scene.store(scene.agents[0], _at(1), True)
    await decide_in(db)
    if not told:
        # Its delivery ended for good with nobody reached, the recovery decided.
        outage.status = NotificationStatus.FAILED
        await db.flush()
    await _to(scene, other)
    await deliver_in(db)

    assert wire.told() == (["down", "up"] if told else [])


# ── switched on again ────────────────────────────────────────────────────────


async def _silent_scene(db: AsyncSession, trigger: str) -> Scene:
    scene = await _alert_scene(db, trigger)
    scene.check.created_at = utc_now() - timedelta(days=1)
    scene.agents[0].last_seen = utc_now() - (
        timedelta(hours=3) if trigger == "agent_offline" else timedelta()
    )
    await db.flush()
    return scene


async def _silence_pass(db: AsyncSession, times: int = 2) -> None:
    for _ in range(times):
        await SilenceAlertCoreService.evaluate(db)
        await deliver_in(db)


async def _heard_from(scene: Scene, trigger: str) -> None:
    if trigger == "agent_offline":
        scene.agents[0].last_seen = utc_now()
    else:
        scene.db.add(
            make_check_result(
                check_id=scene.check.id,
                agent_id=scene.agents[0].id,
                timestamp=utc_now(),
            )
        )
    await scene.db.flush()


@pytest.mark.parametrize("trigger", ["no_data", "agent_offline"])
async def test_a_silence_found_once_switched_on_again_is_told_once(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await _silent_scene(db, trigger)
    await _silence_pass(db)
    assert wire.told() == ["down"]
    await _change(scene, is_enabled=False)
    await _silence_pass(db)
    await _change(scene, is_enabled=True)
    await _silence_pass(db)
    assert wire.told() == ["down", "down"]

    await _heard_from(scene, trigger)
    await _silence_pass(db)
    assert wire.told() == ["down", "down", "up"]


@pytest.mark.parametrize("trigger", ["no_data", "agent_offline"])
async def test_a_silence_that_ended_while_the_alert_was_off_is_told_to_have_ended(
    db: AsyncSession, wire: Wire, trigger: str
) -> None:
    scene = await _silent_scene(db, trigger)
    await _silence_pass(db)
    await _change(scene, is_enabled=False)
    await _heard_from(scene, trigger)
    await _change(scene, is_enabled=True)
    await _silence_pass(db)

    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("watched_throughout", [True, False])
async def test_an_offline_agent_is_told_again_only_when_it_was_not_watched(
    db: AsyncSession, wire: Wire, watched_throughout: bool
) -> None:
    """Attaching a second check of an agent the alert already watches says
    nothing new of the agent."""
    scene = await _silent_scene(db, "agent_offline")
    alert_id, first = scene.alert.id, scene.check.id
    second = make_check(agent_id=scene.agents[0].id)
    db.add(second)
    await db.flush()
    await _silence_pass(db)

    async def attach(*check_ids: UUID) -> None:
        await AlertCoreService.set_checks(
            db, alert_id, list(check_ids), actor_is_admin=True
        )
        await db.get(Alert, alert_id, populate_existing=True)
        db.expire(scene.alert, ["check_mappings"])

    if not watched_throughout:
        await attach()
    await attach(first, second.id)
    await _silence_pass(db)

    assert wire.told() == (["down"] if watched_throughout else ["down", "down"])


async def test_an_alert_attached_to_many_checks_tells_of_an_offline_agent_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _silent_scene(db, "agent_offline")
    more = [make_check(agent_id=scene.agents[0].id) for _ in range(3)]
    db.add_all(more)
    await db.flush()
    await _silence_pass(db)
    await AlertCoreService.bulk_assign_to_checks(
        db, scene.alert.id, [scene.check.id, *(c.id for c in more), more[0].id]
    )
    db.expire(scene.alert, ["check_mappings"])
    await _silence_pass(db)

    assert wire.told() == ["down"]


# ── a certificate ────────────────────────────────────────────────────────────


async def _certificate(scene: Scene, minute: int, metrics: Any) -> None:
    result = make_check_result(
        check_id=scene.check.id,
        agent_id=scene.agents[0].id,
        success=True,
        timestamp=_at(minute),
        metrics=json.dumps(metrics),
    )
    scene.db.add(result)
    await scene.db.flush()
    await AlertEvaluationCoreService.evaluate_check_result(scene.db, result)
    await deliver_in(scene.db)


def _expiring(days: object) -> dict[str, Any]:
    return {"response": {"ssl_certificate": {"days_until_expiration": days}}}


@pytest.mark.parametrize("off", [True, False])
async def test_a_certificate_in_a_band_told_of_is_told_again_once_switched_on(
    db: AsyncSession, wire: Wire, off: bool
) -> None:
    """While it was off the certificate may have been renewed and aged again."""
    scene = await _alert_scene(db, "ssl_cert_expiry")
    await _certificate(scene, 0, _expiring(20))
    if off:
        await _change(scene, is_enabled=False)
        await _change(scene, is_enabled=True)
    await _certificate(scene, 1, _expiring(19))
    await _certificate(scene, 2, _expiring(18))

    assert wire.told() == (["down", "down"] if off else ["down"])


@pytest.mark.parametrize(
    "metrics",
    [
        [1],
        "text",
        {"response": "text"},
        {"response": None},
        {"response": [1]},
        {"response": {"ssl_certificate": "text"}},
        {"response": {"ssl_certificate": [1]}},
    ],
)
async def test_metrics_of_another_shape_hold_no_certificate(
    db: AsyncSession, wire: Wire, caplog: pytest.LogCaptureFixture, metrics: Any
) -> None:
    scene = await _alert_scene(db, "ssl_cert_expiry")
    await _certificate(scene, 0, metrics)

    assert wire.told() == []
    assert "Alert evaluation failed" not in caplog.text


@pytest.mark.parametrize("days", ["soon", [5], {"a": 1}, True, None])
async def test_an_expiry_that_is_no_number_is_told_as_unreadable(
    db: AsyncSession, wire: Wire, days: object
) -> None:
    scene = await _alert_scene(db, "ssl_cert_expiry")
    await _certificate(scene, 0, _expiring(days))

    ((_, context),) = wire.got
    assert "could not be read" in (context.detail or "")


# ── what a notification quotes ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "error",
    [
        "Invalid URL: Port could not be cast to integer value as 'hunter2'",
        "Could not reach https://bob:hunter2/x@api.example.test/",
        "Could not reach https://bob:hunter2@api.example.test/v1",
        "refused postgresql://bob:hunter2@db.example.test/app",
    ],
)
async def test_a_notification_quotes_no_password(
    db: AsyncSession, wire: Wire, error: str
) -> None:
    scene = await make_scene(
        db, check_type="http", target="https://bob:hunter2/x@api.example.test/"
    )
    result = make_check_result(
        check_id=scene.check.id,
        agent_id=scene.agents[0].id,
        success=False,
        timestamp=_at(0),
        error=error,
    )
    db.add(result)
    await db.flush()
    await AlertEvaluationCoreService.evaluate_check_result(db, result)
    await deliver_in(db)

    ((_, context),) = wire.got
    assert context.error_message
    assert "hunter2" not in repr(context)


# ── the providers an alert notifies ──────────────────────────────────────────


async def test_a_deleted_provider_is_not_counted(db: AsyncSession) -> None:
    scene = await make_scene(db)
    before = await AlertCoreService.get_alert_response(db, scene.alert.id)
    await NotificationCoreService.delete_provider(db, scene.provider.id)
    await db.flush()
    after = await AlertCoreService.get_alert_response(db, scene.alert.id)
    listed, _ = await AlertCoreService.list_alert_responses(db, skip=0, limit=100)

    assert before.notification_provider_count == 1
    assert after.notification_provider_count == 0
    assert [a.notification_provider_count for a in listed] == [0]
