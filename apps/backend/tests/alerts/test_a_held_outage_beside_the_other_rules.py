"""An outage a parent holds, beside what else can keep an alert quiet or change what it
goes by meanwhile: once the parent is back and nothing else holds it, an outage that
goes on is told, once, and its end after it."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from alerts.test_parent_down_during_the_failures import (
    Played,
    Run,
    _played,
    family,
    send,
    told,
)
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.check_model import Check
from app.schemas.alert_schema import AlertUpdate
from app.schemas.check_result_schema import AgentReportSubmission
from app.schemas.check_schema import CheckUpdate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import make_agent, make_check
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
DOWN = ["child down"]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _recent(db: AsyncSession, wire: Wire, failures: int = 1) -> Played:
    """A parent and its child whose twentieth minute is about now."""
    played = await _played(db, wire, failures)
    played.start = utc_now() - timedelta(minutes=20)
    return played


async def _held(played: Played, *minutes: int) -> None:
    """The parent and the child fail in each of these minutes, and nothing is told."""
    for minute in minutes:
        await played.run("parent", minute, False)
        assert await played.run("child", minute + 0.2, False) == []


# ── Maintenance windows and snoozes ──────────────────────────────────────────


@pytest.mark.parametrize("back", ["inside", "after"])
async def test_a_window_opened_and_closed_while_the_parent_holds(
    db: AsyncSession, wire: Wire, back: str
) -> None:
    played = await _recent(db, wire)
    await _held(played, 0, 1)
    window = await open_window(db, checks=[played.checks["child"].id], since=17)
    await _held(played, 4, 5)
    if back == "inside":
        await played.run("parent", 6, True)
        assert await played.run("child", 6.2, False) == []
    await close_window(db, window, ago=10)
    await release_in(db)
    assert told(wire) == (DOWN if back == "inside" else [])
    if back == "after":
        await _held(played, 12)
        await played.run("parent", 13, True)
        assert await played.run("child", 13.2, False) == DOWN
    assert await played.run("child", 14.2, False) == []
    assert await played.run("child", 15.2, True) == ["child up"]


async def test_a_window_over_the_parent_alone_hides_nothing_of_the_child(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _recent(db, wire)
    await open_window(db, checks=[played.checks["parent"].id])
    await _held(played, 0, 1)
    await played.run("parent", 2, True)
    assert await played.run("child", 2.2, False) == DOWN


async def test_a_window_whose_checks_come_back_with_their_parent_tells_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _recent(db, wire)
    window = await open_window(
        db, checks=[played.checks["parent"].id], include_dependents=True, since=17
    )
    await _held(played, 4, 5)
    await played.run("parent", 6, True)
    await played.run("child", 6.2, True)
    await close_window(db, window, ago=10)
    await release_in(db)
    assert told(wire) == []


@pytest.mark.parametrize("over", ["while-held", "after"])
async def test_a_snooze_set_while_the_parent_holds(
    db: AsyncSession, wire: Wire, over: str
) -> None:
    played = await _recent(db, wire)
    await _held(played, 0, 1)
    await AlertCoreService.snooze_alert_check(
        db, played.scene.alert.id, played.checks["child"].id, 15
    )
    await _held(played, 2)

    async def end() -> None:
        await db.execute(
            update(AlertCheckMapping).values(
                snoozed_until=utc_now() - timedelta(seconds=1)
            )
        )

    if over == "while-held":
        await end()
        await _held(played, 3)
    await played.run("parent", 4, True)
    if over == "after":
        assert await played.run("child", 4.2, False) == []
        await end()
    assert await played.run("child", 5.2, False) == DOWN
    assert await played.run("child", 6.2, False) == []
    assert await played.run("child", 7.2, True) == ["child up"]


# ── The parent changed in mid-outage ─────────────────────────────────────────


@pytest.mark.parametrize("above", [False, True], ids=["alone", "one-above-is-down"])
@pytest.mark.parametrize("change", ["deleted", "disabled", "moved", "detached"])
async def test_a_parent_changed_in_mid_outage(
    db: AsyncSession, wire: Wire, change: str, above: bool
) -> None:
    """What nothing says is down any longer holds nothing; one above it still does."""
    played = await _recent(db, wire)
    parent, child = played.checks["parent"], played.checks["child"]
    router = make_check(agent_id=parent.agent_id, display_name="router")
    db.add(router)
    await db.flush()
    played.checks["router"] = router
    if above:
        parent.depends_on_check_id = router.id
        await db.flush()
        await played.run("router", 0, False)
    await _held(played, 0, 1)
    if change == "deleted":
        await CheckCoreService.delete_check(db, parent.id)
        del played.checks["parent"]
    elif change == "detached":
        await CheckCoreService.update_check(
            db, child.id, CheckUpdate(depends_on_check_id=router.id if above else None)
        )
    elif change == "disabled":
        await CheckCoreService.update_check(db, parent.id, CheckUpdate(enabled=False))
    else:
        other = make_agent()
        db.add(other)
        await db.flush()
        await CheckCoreService.bulk_modify(
            db, [parent.id], CheckUpdate(), other.id, actor_is_admin=True
        )
    await db.flush()
    await db.refresh(child)
    if above:
        await played.run("router", 2, False)
        assert await played.run("child", 2.2, False) == []
        await played.run("router", 3, True)
    assert await played.run("child", 3.2, False) == DOWN
    assert await played.run("child", 4.2, False) == []
    assert await played.run("child", 5.2, True) == ["child up"]


async def test_a_parent_whose_retries_are_edited_in_mid_outage(
    db: AsyncSession, wire: Wire
) -> None:
    """Its runs are read by the settings it has now: still held, and told in the end."""
    played = await _recent(db, wire)
    parent = played.checks["parent"]
    said = []
    for minute in range(5):
        await played.run("parent", minute, True, 2)
        said.append(await played.run("child", minute + 0.2, False))
        await CheckCoreService.update_check(
            db,
            parent.id,
            CheckUpdate(retry_interval_seconds=30 - minute, timeout_seconds=5 + minute),
        )
    assert said == [[], [], [], DOWN, []]


async def test_a_distribute_parent_that_changes_agent_in_mid_outage(
    db: AsyncSession, wire: Wire
) -> None:
    scene, checks = await family(
        db, "child", failures=1, agents=2, mode="distribute", interval_seconds=60
    )
    parent, child = checks["parent"], checks["child"]
    owner, other = scene.owner_and_other()
    site = make_agent()
    db.add(site)
    await db.flush()
    child.agent_id = site.id
    await db.flush()
    start = utc_now() - timedelta(minutes=20)

    async def run(who: Agent, check: Check, minute: float, ok: bool) -> list[str]:
        before = len(wire.got)
        await send(scene, who, [Run(check, start + timedelta(minutes=minute), ok)])
        return [each for each in told(wire)[before:] if each.startswith("child")]

    await run(owner, parent, 0, False)
    assert await run(site, child, 0.2, False) == []
    owner.last_seen = utc_now() - timedelta(hours=1)
    await db.flush()
    # Judged by its pool's newest until the next agent has run it.
    assert await run(site, child, 1.2, False) == []
    await run(other, parent, 2, False)
    assert await run(site, child, 2.2, False) == []
    await run(other, parent, 3, True)
    assert await run(site, child, 3.2, False) == DOWN
    assert await run(site, child, 4.2, True) == ["child up"]


# ── Late results, the parent and the child on agents of their own ─────────────


@pytest.mark.parametrize(
    "live_first", [False, True], ids=["stored-first", "live-first"]
)
@pytest.mark.parametrize("goes_on", [False, True], ids=["over", "goes-on"])
@pytest.mark.parametrize("cut_off", ["parent", "child"])
async def test_results_that_came_late_from_one_of_two_agents(
    db: AsyncSession, wire: Wire, cut_off: str, goes_on: bool, live_first: bool
) -> None:
    """Both fail for three minutes; one's agent was cut off for them. Told only of what
    goes on once the parent is back, and once, whichever report came first."""
    played = await _played(db, wire, failures=3)
    parent, child = played.checks["parent"], played.checks["child"]
    site = make_agent()
    db.add(site)
    await db.flush()
    child.agent_id = site.id
    await db.flush()
    where = {"parent": played.scene.agents[0], "child": site}
    start = utc_now() - timedelta(minutes=8)

    def runs(minute: int, *, parent_up: bool, child_up: bool) -> dict[str, Run]:
        at = start + timedelta(minutes=minute)
        return {
            "parent": Run(parent, at, parent_up),
            "child": Run(child, at + timedelta(seconds=12), child_up),
        }

    live = "child" if cut_off == "parent" else "parent"
    before = runs(0, parent_up=True, child_up=True)
    down = [runs(minute, parent_up=False, child_up=False) for minute in (1, 2, 3)]
    back = runs(4, parent_up=True, child_up=not goes_on)
    after = runs(5, parent_up=True, child_up=not goes_on)
    for name in ("parent", "child"):
        await send(played.scene, where[name], [before[name]])
    # The third failure is measured before the cut-off agent is back.
    for each in down[:2]:
        await send(played.scene, where[live], [each[live]])
    kept = [each[cut_off] for each in down]

    async def late() -> None:
        await send(played.scene, where[cut_off], kept, stored=True)

    if not live_first:
        await late()
    await send(played.scene, where[live], [down[2][live]], decide=not live_first)
    if live_first:
        # Known, though not decided yet, as the child's third failure is.
        await send(
            played.scene,
            where[cut_off],
            [back[cut_off]],
            stored_left=True,
            late_through=kept[-1].at,
            decide=False,
        )
        await late()
    else:
        await send(played.scene, where[cut_off], [back[cut_off]])
    await send(played.scene, where[live], [back[live]])
    for name in ("parent", "child"):
        await send(played.scene, where[name], [after[name]])
    assert told(wire) == (DOWN if goes_on else [])


# ── The alert changed in mid-hold, and what it repeats ───────────────────────


@pytest.mark.parametrize("change", ["enabled", "trigger", "ticked"])
@pytest.mark.parametrize("told_before", [False, True])
async def test_an_alert_changed_while_the_parent_holds(
    db: AsyncSession, wire: Wire, change: str, told_before: bool
) -> None:
    played = await _recent(db, wire)
    alert, child = played.scene.alert, played.checks["child"]
    if told_before:
        assert await played.run("child", 0.2, False) == DOWN
    await _held(played, 1, 2)
    if change == "enabled":
        await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=False))
        await _held(played, 3)
        await AlertCoreService.update_alert(db, alert.id, AlertUpdate(is_enabled=True))
    elif change == "ticked":
        await AlertCoreService.set_checks(db, alert.id, [], actor_is_admin=True)
        await _held(played, 3)
        await AlertCoreService.set_checks(db, alert.id, [child.id], actor_is_admin=True)
    else:
        await AlertCoreService.update_alert(
            db,
            alert.id,
            AlertUpdate(
                trigger_type="repeated_failure",
                trigger_config={"consecutive_failures": 1},
            ),
        )
    await _held(played, 4)
    await played.run("parent", 5, True)
    # Told again after it was off; one alert's outage goes on through another name.
    again = DOWN if not told_before or change != "trigger" else []
    assert await played.run("child", 5.2, False) == again
    assert await played.run("child", 6.2, False) == []
    assert await played.run("child", 7.2, True) == ["child up"]


async def test_reminders_wait_for_the_parent_and_keep_their_number(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _recent(db, wire)
    played.checks["child"].resend_notification_after = 1
    played.scene.alert.max_resends = 2
    await db.flush()
    assert await played.run("child", 0.2, False) == DOWN
    assert await played.run("child", 1.2, False) == DOWN
    await _held(played, 2, 3, 4)
    await played.run("parent", 5, True)
    assert await played.run("child", 5.2, False) == DOWN
    for minute in (6.2, 7.2):
        assert await played.run("child", minute, False) == []
    assert await played.run("child", 8.2, True) == ["child up"]


async def test_an_outage_first_told_after_a_hold_has_all_its_reminders(
    db: AsyncSession, wire: Wire
) -> None:
    played = await _recent(db, wire)
    played.checks["child"].resend_notification_after = 1
    played.scene.alert.max_resends = 2
    await db.flush()
    await _held(played, 0, 1, 2)
    await played.run("parent", 3, True)
    said = [await played.run("child", minute + 0.2, False) for minute in range(3, 8)]
    assert said == [DOWN, DOWN, DOWN, [], []]


# ── Other alerts under a parent that keeps coming back ───────────────────────


async def _measured(
    played: Played, minute: float, *, latency: float = 5.0, days: int | None = None
) -> list[str]:
    """A run of the child that passed, as slow and with a certificate as good as said."""
    before = len(played.wire.got)
    at = played.start + timedelta(minutes=minute)
    metrics: dict[str, Any] = {"attempts": 1}
    if days is not None:
        expires = utc_now() + timedelta(days=days, hours=1)
        metrics["response"] = {
            "ssl_certificate": {
                "expiration_date": expires.strftime("%b %d %H:%M:%S %Y GMT"),
                "days_until_expiration": days,
            }
        }
    check = played.checks["child"]
    await CheckResultCoreService.process_agent_submission(
        played.scene.db,
        AgentReportSubmission.model_validate(
            {
                "agent_id": str(check.agent_id),
                "timestamp": utc_now().isoformat(),
                "stored": False,
                "stored_left": False,
                "checks": [
                    {
                        "timestamp": at.isoformat(),
                        "success": True,
                        "latency_ms": latency,
                        "metrics": metrics,
                        "check_id": str(check.id),
                        "display_name": check.display_name,
                        "check_type": "ping",
                        "target": "192.0.2.10",
                    }
                ],
            }
        ),
        verified_key_hash=None,
    )
    await deliver_in(played.scene.db)
    return told(played.wire)[before:]


@pytest.mark.parametrize("kind", ["latency", "certificate"])
async def test_a_warning_under_a_parent_that_keeps_coming_back(
    db: AsyncSession, wire: Wire, kind: str
) -> None:
    played = await _recent(db, wire)
    alert = played.scene.alert
    if kind == "latency":
        alert.trigger_type = "threshold"
        alert.trigger_config = {
            "metric": "latency_ms",
            "operator": ">",
            "value": 100,
        }
        bad, good = {"latency": 500.0}, {"latency": 5.0}
    else:
        alert.trigger_type = "ssl_cert_expiry"
        alert.trigger_config = {"days_before_expiry": [14, 7]}
        bad, good = {"days": 5}, {"days": 300}
    await db.flush()
    said = []
    for minute in range(6):
        await played.run("parent", minute, False)
        said.append(await _measured(played, minute + 0.2, **bad))
        await played.run("parent", minute + 0.5, True)
    assert said == [[], [], [], DOWN, [], []]
    assert await _measured(played, 7, **good) == ["child up"]
