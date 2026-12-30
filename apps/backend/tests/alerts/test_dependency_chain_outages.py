"""A chain of four on two agents (switch, hypervisor, VM, service): whoever is told
of what, whichever of them is down and in whatever order they come back."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from app.core.datetime_utils import utc_now
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.heartbeat_model import Heartbeat
from app.models.notification_log_model import NotificationLog
from app.services.core.parent_outage_core_service import ParentOutageCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import make_alert_check_mapping, make_check
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

pytestmark = pytest.mark.integration

LEVELS = ("switch", "hypervisor", "vm", "service")


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


class Site:
    """The chain, each check covered by the scene's alert, the first two run by one
    agent and the others by another; a minute passes with each round."""

    def __init__(self, scene: Scene, wire: Wire, checks: dict[str, Check]) -> None:
        self.scene, self.wire, self.checks = scene, wire, checks
        self.now = utc_now() - timedelta(minutes=40)

    async def round(self, *down: str, silent: tuple[str, ...] = ()) -> list[str]:
        """Every check runs once, from the top down, those in `down` failing and
        those in `silent` left out. What was told: `vm down`, `vm up`."""
        before = len(self.wire.got)
        self.now += timedelta(minutes=1)
        for place, name in enumerate(LEVELS):
            if name not in silent:
                await self.run(name, name not in down, self.now, place)
        return [
            f"{context.check_name} {'up' if context.is_recovery else 'down'}"
            for _, context in self.wire.got[before:]
        ]

    async def run(self, name: str, ok: bool, at: datetime, place: int = 0) -> None:
        await self.scene.report(
            self.scene.agents[LEVELS.index(name) // 2],
            at + timedelta(seconds=place),
            ok,
            check=self.checks[name],
        )

    async def reasons(self, name: str) -> list[str | None]:
        """Why each notification of the check that was held back was."""
        rows = await self.scene.db.scalars(
            select(NotificationLog.error_message)
            .where(
                NotificationLog.check_id == self.checks[name].id,
                NotificationLog.notification_hash == "parent_down",
            )
            .order_by(NotificationLog.sent_at)
        )
        return list(rows)


async def _site(db: AsyncSession, wire: Wire) -> Site:
    scene = await make_scene(db, agents=2, display_name="switch")
    checks = {"switch": scene.check}
    for above, name in zip(LEVELS, LEVELS[1:], strict=False):
        check = make_check(
            agent_id=scene.agents[LEVELS.index(name) // 2].id,
            display_name=name,
            depends_on_check_id=checks[above].id,
        )
        db.add(check)
        await db.flush()
        db.add(make_alert_check_mapping(alert_id=scene.alert.id, check_id=check.id))
        checks[name] = check
    await db.flush()
    site = Site(scene, wire, checks)
    assert await site.round() == []
    return site


async def test_a_dead_switch_makes_one_notification_and_one_recovery(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)

    assert await site.round(*LEVELS) == ["switch down"]
    assert await site.round(*LEVELS) == []
    assert await site.round() == ["switch up"]

    assert await site.reasons("hypervisor") == [
        "Suppressed: parent check 'switch' is down"
    ]
    assert await site.reasons("service") == [
        "Suppressed: 'switch', which it depends on through 'vm', is down"
    ]


async def test_the_middle_down_tells_of_the_middle_alone(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)

    assert await site.round("hypervisor", "vm", "service") == ["hypervisor down"]
    assert await site.round() == ["hypervisor up"]


async def test_the_top_mutes_past_a_middle_that_is_up(
    db: AsyncSession, wire: Wire
) -> None:
    """The VM still answers from where it is watched: the service is muted by the
    switch all the same."""
    site = await _site(db, wire)

    assert await site.round("switch", "service") == ["switch down"]


async def test_the_top_down_then_the_middle_back_from_the_top(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)

    assert await site.round("switch") == ["switch down"]
    assert await site.round(*LEVELS) == []
    # The switch is back; the hypervisor did not come back with it.
    assert await site.round(*LEVELS[1:]) == ["switch up", "hypervisor down"]
    # The hypervisor is back, one VM's service is not.
    assert await site.round("service") == ["hypervisor up", "service down"]
    assert await site.round() == ["service up"]


async def test_the_middle_back_before_the_top_tells_of_nothing_below(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)

    assert await site.round(*LEVELS) == ["switch down"]
    assert await site.round("switch", "vm", "service") == []
    assert await site.round("switch", "service") == []
    # The top is back last, and the service is still down: now it is told.
    assert await site.round("service") == ["switch up", "service down"]


async def test_an_outage_told_before_the_top_failed_ends_with_its_recovery(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)

    assert await site.round("service") == ["service down"]
    assert await site.round(*LEVELS) == ["switch down"]
    assert await site.round("switch", "hypervisor") == ["service up"]
    assert await site.round() == ["switch up"]


async def test_a_disabled_middle_mutes_nobody_and_hides_nothing_above_it(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)
    assert await site.round("hypervisor") == ["hypervisor down"]
    site.checks["hypervisor"].enabled = False
    await db.flush()

    assert await site.round("service", silent=("hypervisor",)) == ["service down"]
    assert await site.round(silent=("hypervisor",)) == ["service up"]
    assert await site.round("switch", "vm", "service", silent=("hypervisor",)) == [
        "switch down"
    ]


async def test_a_silent_middle_mutes_nobody_and_hides_nothing_above_it(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)
    assert await site.round("hypervisor") == ["hypervisor down"]
    # Past its silence threshold: three intervals and a minute.
    site.now += timedelta(minutes=10)

    assert await site.round("service", silent=("hypervisor",)) == ["service down"]
    assert await site.round(silent=("hypervisor",)) == ["service up"]
    assert await site.round("switch", "service", silent=("hypervisor",)) == [
        "switch down"
    ]


async def test_a_top_two_agents_run_mutes_while_either_finds_it_down(
    db: AsyncSession, wire: Wire
) -> None:
    site = await _site(db, wire)
    one, two = site.scene.agents
    switch = site.checks["switch"]
    switch.assignment_mode = "replicate"
    switch.agent_selector = {"agent_ids": [one.agent_name, two.agent_name]}
    await db.flush()
    await site.scene.report(two, site.now + timedelta(seconds=30), False, check=switch)

    assert await site.round("service") == []
    await site.scene.report(two, site.now + timedelta(seconds=30), True, check=switch)
    assert await site.round("service") == ["service down"]


async def test_a_heartbeat_above_is_read_as_its_last_call(
    db: AsyncSession, wire: Wire
) -> None:
    """No write makes a heartbeat a parent; one put there by hand is read by the same
    rule as any check's health."""
    site = await _site(db, wire)
    beat = make_check(
        agent_id=site.scene.agents[0].id, display_name="job", check_type="heartbeat"
    )
    db.add(beat)
    await db.flush()
    db.add(
        Heartbeat(
            check_id=beat.id,
            token_hash="0" * 64,
            token="x",
            grace_seconds=60,
            waiting_since=utc_now() - timedelta(minutes=50),
            due_at=utc_now() + timedelta(hours=1),
            last_result_at=utc_now() - timedelta(minutes=50),
            last_success=False,
        )
    )
    site.checks["switch"].depends_on_check_id = beat.id
    await db.flush()

    assert await site.round("service") == []
    assert "'job', which it depends on" in str(await site.reasons("service"))


async def test_a_check_in_a_stored_loop_never_mutes_itself(
    db: AsyncSession, wire: Wire
) -> None:
    """No write makes one; a loop put there by hand hides no outage."""
    site = await _site(db, wire)
    site.checks["switch"].depends_on_check_id = site.checks["service"].id
    await db.flush()

    assert await site.round("vm") == ["vm down"]


async def test_a_long_chain_is_read_in_as_many_statements_as_a_short_one(
    db: AsyncSession, wire: Wire
) -> None:
    """Placed by selector, so its runners are read too."""
    site = await _site(db, wire)
    for check in site.checks.values():
        check.assignment_mode = "replicate"
        check.agent_selector = {"agent_ids": [a.agent_name for a in site.scene.agents]}
    await db.flush()
    await site.round("switch")
    ids = {name: check.id for name, check in site.checks.items()}
    connection = await db.connection()
    counted: list[str] = []

    def count(_c: object, _cur: object, statement: str, *_: object) -> None:
        counted.append(statement)

    async def statements(name: str) -> int:
        db.expire_all()
        check = await db.get_one(Check, ids[name])
        result = await db.scalar(
            select(CheckResult)
            .where(CheckResult.check_id == ids[name])
            .options(selectinload(CheckResult.agent))
            .limit(1)
        )
        assert result is not None
        counted.clear()
        down = await ParentOutageCoreService.of_result(db, check, result)
        assert down is not None and down.check.display_name == "switch"
        return len(counted)

    event.listen(connection.sync_connection, "before_cursor_execute", count)
    try:
        short = await statements("hypervisor")
        long = await statements("service")
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", count)
    assert short == long, counted
    assert long <= 9, counted
