"""A global alert's coverage changing between real sessions, and the outage it
tells of once it covers the check again."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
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
                    if await s.scalar(
                        select(func.count())
                        .select_from(text("pg_locks"))
                        .where(text("NOT granted"))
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
    alert is put back: the outage is told of exactly once by then."""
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
    assert await _states(worker_db, alert_id) == ["status:down"]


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


# ── Several agents, and a latency alert ─────────────────────────────────────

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


async def _second_agent(worker_db, check_id: UUID) -> UUID:
    """Make the check run on every agent, and add one."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        first = (
            await s.execute(select(Agent).join(Check).where(Check.id == check_id))
        ).scalar_one()
        names = [first.agent_name, agent.agent_name]
        await s.execute(
            update(Check)
            .where(Check.id == check_id)
            .values(assignment_mode="replicate", agent_selector={"agent_ids": names})
        )
        await s.commit()
        return agent.id


@pytest.mark.parametrize(
    "both_up", [True, False], ids=["all up at once", "never all up"]
)
async def test_a_replicate_checks_outage_ended_while_off_only_if_all_were_up(
    worker_db, both_up: bool
) -> None:
    """Each agent recovers while the alert is off. The outage ended only if both
    were up at one moment; when their failures overlap it is the one told of."""
    alert_id, check_id, one = await _seed(worker_db)
    two = await _second_agent(worker_db, check_id)
    await _report_at(worker_db, check_id, one, True)
    await _report_at(worker_db, check_id, two, False)
    assert await _states(worker_db, alert_id) == ["status:down"]
    await _tick(worker_db, alert_id, check_id, False)
    if not both_up:
        await _report_at(worker_db, check_id, one, False)
    await _report_at(worker_db, check_id, two, True)
    await _report_at(worker_db, check_id, two, False)
    await _tick(worker_db, alert_id, check_id, True)
    await _report_at(worker_db, check_id, two, False)
    told = ["status:down"] * (2 if both_up else 1)
    assert await _states(worker_db, alert_id) == told


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "timeouts alone"])
async def test_a_latency_breach_that_ended_while_off_is_over(
    worker_db, ended: bool
) -> None:
    """A result with no latency says nothing of the breach."""
    alert_id, check_id, agent_id = await _seed(worker_db)
    async with worker_db() as s:
        await AlertCoreService.update_alert(
            s,
            alert_id,
            AlertUpdate(
                trigger_type="threshold",
                trigger_config={"metric": "latency_ms", "operator": ">", "value": 100},
            ),
        )
        await s.commit()
    await _report_at(worker_db, check_id, agent_id, True, SLOW)
    assert len(await _states(worker_db, alert_id)) == 1
    await _enable(worker_db, alert_id, False)
    await _report_at(worker_db, check_id, agent_id, ended, QUICK if ended else None)
    await _enable(worker_db, alert_id, True)
    await _report_at(worker_db, check_id, agent_id, True, SLOW)
    await _report_at(worker_db, check_id, agent_id, True, SLOW)
    assert len(await _states(worker_db, alert_id)) == (2 if ended else 1)


async def test_an_edit_during_an_outage_does_not_tell_of_it_again(worker_db) -> None:
    alert_id, check_id, agent_id = await _seed(worker_db)
    await _report_at(worker_db, check_id, agent_id, True)
    await _report_at(worker_db, check_id, agent_id, False)
    async with worker_db() as s:
        await AlertCoreService.update_alert(s, alert_id, AlertUpdate(description="x"))
        await s.commit()
    await _report_at(worker_db, check_id, agent_id, False)
    assert await _states(worker_db, alert_id) == ["status:down"]
