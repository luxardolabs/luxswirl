"""A global alert's coverage changing between real sessions, and the outage it
tells of once it covers the check again."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
)
from fixtures.outbox import decide_committed
from sqlalchemy import func, select, text, update

pytestmark = pytest.mark.integration


async def _seed(worker_db, **config: Any) -> tuple[UUID, UUID, UUID]:
    async with worker_db() as s:
        agent, provider = make_agent(), make_notification_provider()
        alert = make_alert(
            is_global=True, trigger_type="status_change", trigger_config=config
        )
        s.add_all([agent, provider, alert])
        await s.flush()
        check = make_check(agent_id=agent.id)
        s.add_all(
            [
                check,
                make_alert_notification_mapping(
                    alert_id=alert.id, notification_provider_id=provider.id
                ),
            ]
        )
        await s.commit()
        return alert.id, check.id, agent.id


async def _report(worker_db, check_id: UUID, agent_id: UUID, ok: bool) -> None:
    async with worker_db() as s:
        r = make_check_result(
            check_id=check_id, agent_id=agent_id, success=ok, timestamp=utc_now()
        )
        s.add(r)
        await s.flush()
        await AlertDecisionCoreService.queue_report_results(
            s, [(check_id, r.timestamp)]
        )
        await s.commit()


async def _delivered(worker_db) -> None:
    """Every notification decided so far reached its provider."""
    async with worker_db() as s:
        await s.execute(
            update(NotificationLog)
            .where(NotificationLog.status == "pending")
            .values(status="sent", delivered_at=utc_now())
        )
        await s.commit()


async def _states(worker_db, alert_id: UUID) -> list[str | None]:
    async with worker_db() as s:
        return list(
            await s.scalars(
                select(NotificationLog.notification_hash)
                .where(NotificationLog.alert_id == alert_id)
                .order_by(NotificationLog.decision_seq)
            )
        )


async def _tick(worker_db, alert_id: UUID, check_id: UUID, on: bool) -> None:
    async with worker_db() as s:
        await AlertCoreService.sync_check_alerts(s, check_id, [alert_id] if on else [])
        await s.commit()


async def _enable(worker_db, alert_id: UUID, on: bool) -> None:
    async with worker_db() as s:
        await AlertCoreService.update_alert(s, alert_id, AlertUpdate(is_enabled=on))
        await s.commit()


@pytest.mark.parametrize("order", ["snoozed first", "snoozed while off", "raced"])
async def test_a_pair_switched_back_on_is_not_silenced_by_an_old_snooze(
    worker_db, order: str
) -> None:
    """A switch-off ends a snooze; one that lands beside or after it must not
    outlive the switch back on. Control: "snoozed first"."""
    alert_id, check_id, agent_id = await _seed(worker_db)

    async def snooze() -> None:
        async with worker_db() as s:
            try:
                await AlertCoreService.snooze_alert_check(s, alert_id, check_id, 60)
                await s.commit()
            except NotFoundException:
                await s.rollback()

    if order == "snoozed first":
        await snooze()
        await _tick(worker_db, alert_id, check_id, False)
    elif order == "snoozed while off":
        await _tick(worker_db, alert_id, check_id, False)
        await snooze()
    else:
        async with worker_db() as off:
            await AlertCoreService.sync_check_alerts(off, check_id, [])
            task = asyncio.create_task(snooze())
            for _ in range(200):
                async with worker_db() as s:
                    # The server's sessions are every test worker's.
                    if await s.scalar(
                        select(func.count())
                        .select_from(text("pg_stat_activity"))
                        .where(
                            text(
                                "wait_event_type = 'Lock'"
                                " AND datname = current_database()"
                            )
                        )
                    ):
                        break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("the snooze never waited")
            await off.commit()
        await task
    async with worker_db() as s:
        row = (await s.scalars(select(AlertCheckMapping))).one()
        assert (row.is_enabled, row.snoozed_until) == (False, None)
    await _tick(worker_db, alert_id, check_id, True)
    await _report(worker_db, check_id, agent_id, False)
    await decide_committed()
    assert await _states(worker_db, alert_id) == ["status:down"]


@pytest.mark.parametrize("how", ["never off (control)", "pair", "alert"])
async def test_an_outage_that_began_while_off_is_told_once_on(
    worker_db, how: str
) -> None:
    """Told of outage 1; off; outage 1 ends; outage 2 begins; on again."""
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _report(worker_db, check_id, agent_id, False)
    await decide_committed()
    await _delivered(worker_db)
    if how == "pair":
        await _tick(worker_db, alert_id, check_id, False)
    elif how == "alert":
        await _enable(worker_db, alert_id, False)
    await _report(worker_db, check_id, agent_id, True)
    await decide_committed()
    if how == "pair":
        await _tick(worker_db, alert_id, check_id, True)
    elif how == "alert":
        await _enable(worker_db, alert_id, True)
    await _report(worker_db, check_id, agent_id, False)
    await decide_committed()
    downs = [s for s in await _states(worker_db, alert_id) if s == "status:down"]
    assert len(downs) == 2


@pytest.mark.parametrize("change", ["disable", "untick", "rescope"])
async def test_a_result_queued_before_a_change_and_decided_beside_it(
    worker_db, change: str
) -> None:
    """The change is written, uncommitted, while the decision runs; then the
    alert is put back: the outage is told of by then."""
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _report(worker_db, check_id, agent_id, False)
    async with worker_db() as s:
        if change == "disable":
            await AlertCoreService.update_alert(
                s, alert_id, AlertUpdate(is_enabled=False)
            )
        elif change == "untick":
            await AlertCoreService.sync_check_alerts(s, check_id, [])
        else:
            await AlertCoreService.update_alert(
                s,
                alert_id,
                AlertUpdate(trigger_config={"check_filters": {"tags": ["none"]}}),
            )
        await s.flush()
        await asyncio.wait_for(decide_committed(), 15)
        await s.commit()
    assert await _states(worker_db, alert_id) == ["status:down"]
    await _delivered(worker_db)
    await _report(worker_db, check_id, agent_id, False)
    await decide_committed()
    if change == "disable":
        await _enable(worker_db, alert_id, True)
    elif change == "untick":
        await _tick(worker_db, alert_id, check_id, True)
    else:
        async with worker_db() as s:
            await AlertCoreService.update_alert(
                s, alert_id, AlertUpdate(trigger_config={})
            )
            await s.commit()
    await _report(worker_db, check_id, agent_id, False)
    await decide_committed()
    # Switched on again it starts afresh; a filter put back does not.
    afresh = [] if change == "rescope" else ["before:check:down", "status:down"]
    assert await _states(worker_db, alert_id) == ["status:down", *afresh]


@pytest.mark.parametrize("change", ["enable", "tick"])
async def test_an_alert_turned_on_during_an_outage_tells_of_it_once(
    worker_db, change: str
) -> None:
    alert_id, check_id, agent_id = await _seed(worker_db)
    if change == "enable":
        await _enable(worker_db, alert_id, False)
    else:
        await _tick(worker_db, alert_id, check_id, False)
    await _report(worker_db, check_id, agent_id, False)
    await decide_committed()
    async with worker_db() as s:
        if change == "enable":
            await AlertCoreService.update_alert(
                s, alert_id, AlertUpdate(is_enabled=True)
            )
        else:
            await AlertCoreService.sync_check_alerts(s, check_id, [alert_id])
        await s.flush()
        await _report(worker_db, check_id, agent_id, False)
        await asyncio.wait_for(decide_committed(), 15)
        await s.commit()
    for _ in range(2):
        await _report(worker_db, check_id, agent_id, False)
        await decide_committed()
    assert await _states(worker_db, alert_id) == ["status:down"]


# ── What starts an alert afresh, and what does not ──────────────────────────

SLOW, QUICK = 900.0, 5.0


async def _report_at(
    worker_db, check_id: UUID, agent_id: UUID, ok: bool, latency: float | None = QUICK
) -> None:
    async with worker_db() as s:
        r = make_check_result(
            check_id=check_id,
            agent_id=agent_id,
            success=ok,
            latency_ms=latency,
            timestamp=utc_now(),
        )
        s.add(r)
        await s.flush()
        await AlertDecisionCoreService.queue_report_results(
            s, [(check_id, r.timestamp)]
        )
        await s.commit()
    await decide_committed()
    await _delivered(worker_db)


async def test_an_edit_during_an_outage_does_not_tell_of_it_again(worker_db) -> None:
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _report_at(worker_db, check_id, agent_id, True)
    await _report_at(worker_db, check_id, agent_id, False)
    async with worker_db() as s:
        await AlertCoreService.update_alert(s, alert_id, AlertUpdate(description="x"))
        await s.commit()
    await _report_at(worker_db, check_id, agent_id, False)
    assert await _states(worker_db, alert_id) == ["status:down"]


async def _threshold(worker_db, alert_id: UUID, value: int, operator: str) -> None:
    async with worker_db() as s:
        await AlertCoreService.update_alert(
            s,
            alert_id,
            AlertUpdate(
                trigger_type="threshold",
                trigger_config={
                    "metric": "latency_ms",
                    "operator": operator,
                    "value": value,
                },
            ),
        )
        await s.commit()


@pytest.mark.parametrize(
    ("operator", "first", "second", "latencies"),
    [
        (">", 500, 550, [600.0, 620.0, 900.0]),  # control: every one breaches both
        (">", 500, 800, [600.0, 620.0, 900.0]),
        (">", 500, 800, [600.0, 900.0, 900.0]),
        ("<", 100, 50, [80.0, 70.0, 20.0]),
    ],
    ids=["control", "raised", "raised, one result before", "lowered below"],
)
async def test_a_threshold_edited_during_a_worsening_breach_is_one_breach(
    worker_db, operator: str, first: int, second: int, latencies: list[float]
) -> None:
    """docs/user-guide/alerts.md: editing the threshold during a breach keeps
    it. The alert is on throughout; every result it judges is a breach."""
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _threshold(worker_db, alert_id, first, operator)
    for ms in latencies[:2]:
        await _report_at(worker_db, check_id, agent_id, True, ms)
    assert await _states(worker_db, alert_id) == ["threshold:breached"]
    await _threshold(worker_db, alert_id, second, operator)
    await _report_at(worker_db, check_id, agent_id, True, latencies[2])
    assert await _states(worker_db, alert_id) == ["threshold:breached"]


async def _seen(worker_db, agent_id: UUID, *, online: bool) -> None:
    async with worker_db() as s:
        await s.execute(
            update(Agent)
            .where(Agent.id == agent_id)
            .values(last_seen=utc_now() - timedelta(hours=0 if online else 2))
        )
        await s.commit()


async def _distributed(worker_db, check_id: UUID, one: UUID) -> tuple[UUID, UUID]:
    """The check distributed over two agents: its first choice, and the other."""
    async with worker_db() as s:
        other = make_agent()
        s.add(other)
        await s.flush()
        first = await s.get(Agent, one)
        assert first is not None
        await s.execute(
            update(Check)
            .where(Check.id == check_id)
            .values(
                assignment_mode="distribute",
                agent_selector={"agent_ids": [first.agent_name, other.agent_name]},
            )
        )
        await s.commit()
    async with worker_db() as s:
        check = (await s.scalars(select(Check).where(Check.id == check_id))).one()
        (owner,) = await AgentAssignmentCoreService.agents_running(s, check)
    return owner, other.id if owner == one else one


@pytest.mark.parametrize("off", ["never (control)", "alert", "pair"])
async def test_an_outage_that_ended_on_the_agent_that_took_over(
    worker_db, off: str
) -> None:
    """Told of an outage from A. A's host goes down for maintenance, so B runs
    the check, which is up. A comes back, and the check fails there."""
    alert_id, check_id, one = await _seed(worker_db)
    a, b = await _distributed(worker_db, check_id, one)
    await _report_at(worker_db, check_id, a, False)
    assert await _states(worker_db, alert_id) == ["status:down"]
    if off == "alert":
        await _enable(worker_db, alert_id, False)
    elif off == "pair":
        await _tick(worker_db, alert_id, check_id, False)
    await _seen(worker_db, a, online=False)
    await _report_at(worker_db, check_id, b, True)
    await _report_at(worker_db, check_id, b, True)
    await _seen(worker_db, a, online=True)
    if off == "alert":
        await _enable(worker_db, alert_id, True)
    elif off == "pair":
        await _tick(worker_db, alert_id, check_id, True)
    for _ in range(3):
        await _report_at(worker_db, check_id, a, False)
    states = await _states(worker_db, alert_id)
    assert states.count("status:down") == 2, states


@pytest.mark.parametrize("off", [False, True], ids=["control", "off"])
async def test_an_outage_that_ended_on_another_agent_of_a_manual_check(
    worker_db, off: bool
) -> None:
    """The operator moves the check to B while the alert is off, then back."""
    alert_id, check_id, a = await _seed(worker_db)
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.commit()
        b = agent.id

    async def move(to: UUID) -> None:
        async with worker_db() as s:
            await s.execute(
                update(Check).where(Check.id == check_id).values(agent_id=to)
            )
            await s.commit()

    await _report_at(worker_db, check_id, a, False)
    if off:
        await _enable(worker_db, alert_id, False)
    await move(b)
    await _report_at(worker_db, check_id, b, True)
    await move(a)
    if off:
        await _enable(worker_db, alert_id, True)
    await _report_at(worker_db, check_id, a, False)
    states = await _states(worker_db, alert_id)
    assert states.count("status:down") == 2, states


@pytest.mark.parametrize("how", ["pair", "alert"])
async def test_an_outage_that_goes_on_is_told_again_once_on_again(
    worker_db, how: str
) -> None:
    """Nothing saw whether it ended meanwhile; its end is then told of once."""
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _report_at(worker_db, check_id, agent_id, False)
    for on in (False, True):
        if how == "pair":
            await _tick(worker_db, alert_id, check_id, on)
        else:
            await _enable(worker_db, alert_id, on)
        await _report_at(worker_db, check_id, agent_id, False)
    await _report_at(worker_db, check_id, agent_id, False)
    for _ in range(2):
        await _report_at(worker_db, check_id, agent_id, True)
    assert await _states(worker_db, alert_id) == [
        "status:down",
        "before:check:down",
        "status:down",
        "status:up",
    ]


async def test_a_latency_breach_starts_afresh_too(worker_db) -> None:
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _threshold(worker_db, alert_id, 100, ">")
    await _report_at(worker_db, check_id, agent_id, True, SLOW)
    for on in (False, True):
        await _enable(worker_db, alert_id, on)
    await _report_at(worker_db, check_id, agent_id, True, SLOW)
    states = await _states(worker_db, alert_id)
    assert states == [
        "threshold:breached",
        "before:threshold:breached",
        "threshold:breached",
    ]


async def test_assigning_an_alert_a_check_has_already_tells_nothing_again(
    worker_db,
) -> None:
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _report_at(worker_db, check_id, agent_id, False)
    async with worker_db() as s:
        await AlertCoreService.bulk_assign_to_checks(s, alert_id, [check_id])
        await AlertCoreService.update_alert(s, alert_id, AlertUpdate(is_enabled=True))
        await s.commit()
    await _report_at(worker_db, check_id, agent_id, False)
    assert await _states(worker_db, alert_id) == ["status:down"]


@pytest.mark.parametrize("by", ["list", "check form"])
async def test_a_check_taken_off_an_alerts_list_and_put_back_starts_afresh(
    worker_db, by: str
) -> None:
    alert_id, check_id, agent_id = await _seed(worker_db)
    async with worker_db() as s:
        await s.execute(update(Alert).values(is_global=False))
        await AlertCoreService.add_check(s, alert_id, check_id)
        await s.commit()
    await _report_at(worker_db, check_id, agent_id, False)
    for ids in ([], [check_id]):
        async with worker_db() as s:
            if by == "list":
                await AlertCoreService.set_checks(s, alert_id, ids, actor_is_admin=True)
            else:
                await AlertCoreService.sync_check_alerts(
                    s, check_id, [alert_id] if ids else []
                )
            await s.commit()
        await _report_at(worker_db, check_id, agent_id, not ids)
    states = await _states(worker_db, alert_id)
    assert states == ["status:down", "before:check:down", "status:down"]
