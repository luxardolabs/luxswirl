"""A certificate renewed while its alert is kept quiet (a snooze, a parent's outage, an agent
cut off), and one end that waits for every agent, each result decided by the worker."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.models.notification_log_model import NotificationLog
from app.schemas.check_result_schema import ReportDelivery
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from fixtures.alert_scene import (
    FIRST,
    Scene,
    Wire,
    make_scene,
    open_wire,
    second_provider,
)
from fixtures.factories import (
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
)
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
ONE = {"days_thresholds": [30]}
FAIL: dict[str, Any] = {
    "success": False,
    "latency_ms": None,
    "error_kind": "connection_refused",
}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _scene(
    db: AsyncSession, agents: int = 2, interval: int = 3600, **alert: Any
) -> Scene:
    return await make_scene(
        db,
        agents=agents,
        mode="replicate",
        interval_seconds=interval,
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": ONE,
            "notify_on_recovery": True,
            **alert,
        },
    )


async def _store(
    scene: Scene, who: int, ago: float, days: object = None, **over: Any
) -> datetime:
    at = utc_now() - timedelta(minutes=ago)
    seen = {} if days is None else {"ssl_certificate": {"days_until_expiration": days}}
    scene.db.add(
        make_check_result(
            check_id=scene.check.id,
            agent_id=scene.agents[who].id,
            timestamp=at,
            metrics=json.dumps({"response": seen}),
            **{"success": True, "latency_ms": 5.0, **over},
        )
    )
    await scene.db.flush()
    return at


async def _sees(
    scene: Scene, who: int, ago: float, days: object = None, **over: Any
) -> None:
    """Stored `ago` minutes ago by agent `who`, decided and delivered by the workers."""
    at = await _store(scene, who, ago, days, **over)
    await AlertDecisionCoreService.queue_report_results(
        scene.db, [(scene.check.id, at)]
    )
    await deliver_in(scene.db)


def _said(wire: Wire, host: str = FIRST) -> list[str]:
    return [
        ("up " if c.is_recovery else "")
        + (c.detail or "").removeprefix("SSL certificate expires in ")
        for at, c in wire.got
        if at == host
    ]


@pytest.mark.parametrize("covered", [False, True], ids=["control", "window"])
async def test_a_covered_agent_that_fails_holds_the_end(
    db: AsyncSession, wire: Wire, covered: bool
) -> None:
    scene = await _scene(db)
    await _sees(scene, 0, 50, 5)
    await _sees(scene, 1, 49, 90)
    window = (
        await open_window(db, agents=[scene.agents[0].id], since=45)
        if covered
        else None
    )
    await _sees(scene, 0, 40, **FAIL)
    await _sees(scene, 1, 39, 90)
    assert _said(wire) == ["5 days"]
    if window:
        await close_window(db, window)
        await release_in(db)
    await _sees(scene, 0, 0.2, 5)
    await _sees(scene, 1, 0.1, 90)
    assert _said(wire) == ["5 days"]


@pytest.mark.parametrize("window", [False, True], ids=["control", "window"])
async def test_no_end_is_told_while_a_closed_window_is_settled(
    db: AsyncSession, wire: Wire, window: bool
) -> None:
    scene = await _scene(db)
    status = make_alert(
        trigger_type="status_change", trigger_config={"on_status": ["error"]}
    )
    db.add(status)
    await db.flush()
    db.add_all(
        [
            make_alert_notification_mapping(
                alert_id=status.id, notification_provider_id=scene.provider.id
            ),
            make_alert_check_mapping(alert_id=status.id, check_id=scene.check.id),
        ]
    )
    await db.flush()
    await _sees(scene, 0, 50, 5)
    await _sees(scene, 1, 49, 90)
    opened = (
        await open_window(db, checks=[scene.check.id], since=45) if window else None
    )
    await _sees(scene, 0, 40, **FAIL)
    if opened:
        await close_window(db, opened)
    await _sees(scene, 1, 0.3, 90)
    certificate = [c for _, c in wire.got if c.detail]
    assert [c.is_recovery for c in certificate] == [False]


@pytest.mark.parametrize("snoozed", [False, True], ids=["control", "snoozed"])
async def test_a_renewal_within_the_band_under_a_snooze_is_no_news(
    db: AsyncSession, wire: Wire, snoozed: bool
) -> None:
    scene = await _scene(db, agents=1)
    await _sees(scene, 0, 50, 3)
    mapping = await AlertCRUD.get_check_mapping(db, scene.alert.id, scene.check.id)
    assert mapping
    if snoozed:
        mapping.snoozed_until = utc_now() + timedelta(hours=1)
        await db.flush()
    await _sees(scene, 0, 40, 6)
    mapping.snoozed_until = None
    await db.flush()
    await _sees(scene, 0, 30, 6)
    assert _said(wire) == ["3 days"]


@pytest.mark.parametrize("parent_down", [False, True], ids=["control", "parent"])
async def test_a_renewal_within_the_band_under_a_parents_outage_is_no_news(
    db: AsyncSession, wire: Wire, parent_down: bool
) -> None:
    scene = await _scene(db, agents=1)
    parent = make_check(agent_id=scene.agents[0].id, interval_seconds=3600)
    db.add(parent)
    await db.flush()
    scene.check.depends_on_check_id = parent.id
    await db.flush()

    async def parent_is(ok: bool, ago: float) -> None:
        db.add(
            make_check_result(
                check_id=parent.id,
                agent_id=scene.agents[0].id,
                timestamp=utc_now() - timedelta(minutes=ago),
                success=ok,
            )
        )
        await db.flush()

    await parent_is(True, 55)
    await _sees(scene, 0, 50, 3)
    await parent_is(not parent_down, 45)
    await _sees(scene, 0, 40, 6)
    await parent_is(True, 35)
    await _sees(scene, 0, 30, 6)
    assert _said(wire) == ["3 days"]


@pytest.mark.parametrize("cut_off", [False, True], ids=["control", "cut_off"])
async def test_a_renewal_within_the_band_in_a_backlog_is_no_news(
    db: AsyncSession, wire: Wire, cut_off: bool
) -> None:
    scene = await _scene(db, agents=1)
    await _sees(scene, 0, 50, 3)
    if cut_off:
        late = [await _store(scene, 0, ago, 6) for ago in (40, 35, 30)]
        await AlertDecisionCoreService.queue_report_results(
            db,
            [(scene.check.id, at) for at in late],
            delivery=ReportDelivery(stored=True, stored_left=False),
            agent=scene.agents[0],
        )
        await deliver_in(db)
    else:
        for ago in (40, 35, 30):
            await _sees(scene, 0, ago, 6)
    await _sees(scene, 0, 1, 6)
    assert _said(wire) == ["3 days"]


async def test_many_reminders_of_one_certificate_repeat_no_others_warning(
    db: AsyncSession, wire: Wire
) -> None:
    rounds = 105
    scene = await _scene(db, resend_interval_minutes=60)
    await second_provider(scene)
    await _sees(scene, 1, 151, 25)
    await _sees(scene, 0, 150, 5)
    for n in range(rounds):
        await scene.age_log(61)
        await _sees(scene, 0, 149 - n, 5)
    await _sees(scene, 1, 1, 25)
    said = _said(wire)
    assert said.count("5 days") == rounds + 1
    assert said.count("25 days") == 1


async def test_one_that_nears_its_expiry_under_a_snooze_is_told_after_it(
    db: AsyncSession, wire: Wire
) -> None:
    """It took the place of the one told of, but was good for longer then."""
    scene = await _scene(db)
    await _sees(scene, 0, 90, 5)
    await _sees(scene, 1, 89, 4)
    assert _said(wire) == ["5 days", "4 days"][: len(wire.got)]
    before = _said(wire)
    await _sees(scene, 1, 80, 31)
    mapping = await AlertCRUD.get_check_mapping(db, scene.alert.id, scene.check.id)
    assert mapping
    mapping.snoozed_until = utc_now() + timedelta(hours=1)
    await db.flush()
    # A day goes by: the same certificate, now within the band.
    await _sees(scene, 1, 40, 30)
    await _sees(scene, 1, 35, 30)
    mapping.snoozed_until = None
    await db.flush()
    await _sees(scene, 1, 30, 30)
    assert _said(wire) == [*before, "30 days"]


async def test_two_certificates_told_of_as_one_before_an_upgrade_are_told_no_more(
    db: AsyncSession, wire: Wire
) -> None:
    """An earlier release's row names no certificate and stood for both."""
    scene = await _scene(db)
    await _sees(scene, 0, 50, 5)
    await _sees(scene, 1, 49, 5)
    assert _said(wire) == ["5 days"]
    await db.execute(update(NotificationLog).values(notification_hash="ssl:lte:30"))
    await _store(scene, 1, 45, 20)
    for ago in (40, 30, 20):
        await _sees(scene, 0, ago, 5)
        await _sees(scene, 1, ago - 1, 20)
    assert _said(wire) == ["5 days"]
