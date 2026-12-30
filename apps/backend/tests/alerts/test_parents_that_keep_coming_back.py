"""A parent that keeps coming back stops holding what depends on it at the third failing
result that follows a return, however seldom either of them runs, and what is read to
know so does not grow with the parent's results."""

from __future__ import annotations

import json
import time
from collections.abc import Collection, Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from alerts.test_a_held_outage_beside_the_other_rules import _measured
from alerts.test_parent_down_during_the_failures import Played, _played, family
from alerts.test_silence_alerts import _agent, _alert, _check, _evaluate
from app.core.datetime_utils import utc_now
from app.crud.parent_outage_crud import Failing, ParentOutageCRUD, attempts_in
from app.models.check_result_model import CheckResult
from app.schemas.check_result_schema import metrics_json
from app.services.core.parent_outage_core_service import ParentOutageCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import make_check, make_check_result
from sqlalchemy import Text, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _parent_each_minute(played: Played, minutes: int, *, flaps: bool) -> None:
    """The parent's run each minute: passed on its second attempt every time, or, when
    it `flaps`, down on even minutes and up on odd ones."""
    parent = played.checks["parent"]
    played.scene.db.add_all(
        make_check_result(
            check_id=parent.id,
            agent_id=parent.agent_id,
            timestamp=played.start + timedelta(minutes=minute),
            success=not flaps or minute % 2 == 1,
            latency_ms=5.0,
            metrics=json.dumps({"attempts": 1 if flaps else 2}),
        )
        for minute in range(minutes)
    )
    await played.scene.db.flush()


@pytest.mark.parametrize("flaps", [False, True], ids=["retried", "flaps"])
@pytest.mark.parametrize("every", [4, 30, 60])
async def test_a_check_run_seldom_is_told_at_its_fourth_failure(
    db: AsyncSession, wire: Wire, every: int, flaps: bool
) -> None:
    played = await _played(db, wire)
    played.checks["child"].interval_seconds = every * 60
    runs = 6
    played.start = utc_now() - timedelta(minutes=every * runs + 1)
    # Ends as the child's last run begins, on a minute the parent is down.
    await _parent_each_minute(played, every * (runs - 1) + 1, flaps=flaps)
    said = [await played.run("child", n * every + 0.2, False) for n in range(runs)]
    assert said == [[], [], [], ["child down"], [], []]


@pytest.mark.parametrize("hours", [4, 12, 24])
async def test_a_check_run_a_few_times_a_day_is_told_at_its_fourth_failure(
    db: AsyncSession, wire: Wire, hours: int
) -> None:
    """The parent is down as each run of the child begins, and back a minute later."""
    played = await _played(db, wire)
    played.checks["child"].interval_seconds = hours * 3600
    runs = 5
    played.start = utc_now() - timedelta(hours=hours * runs)
    said = []
    for n in range(runs):
        at = n * hours * 60
        await played.run("parent", at, False)
        said.append(await played.run("child", at + 0.2, False))
        await played.run("parent", at + 1, True)
    assert said == [[], [], [], ["child down"], []]


async def test_a_parent_down_for_many_runs_at_a_time_is_counted_by_its_returns(
    db: AsyncSession, wire: Wire
) -> None:
    """Down for 20 runs of the child, back for none of them, three times over."""
    played = await _played(db, wire)
    said = []
    for minute in range(64):
        await played.run("parent", minute, False)
        said += await played.run("child", minute + 0.2, False)
        if minute % 20 == 19:
            await played.run("parent", minute + 0.5, True)
        assert said == ([] if minute < 60 else ["child down"]), minute


async def test_a_return_before_the_first_failure_is_not_counted(
    db: AsyncSession, wire: Wire
) -> None:
    """Three returns, the first of them after a success: the fifth failure is told."""
    played = await _played(db, wire)
    await played.run("child", 0, True)
    said = []
    for minute in range(1, 6):
        await played.run("parent", minute - 0.5, True)
        await played.run("parent", minute, False)
        said.append(await played.run("child", minute + 0.2, False))
    assert said == [[], [], [], ["child down"], []]


@pytest.mark.parametrize(
    ("metrics", "attempts"),
    [
        (metrics_json({"response": {"x": "y" * 3000}, "attempts": 1}), 1),
        (metrics_json({"attempts": 11}), 11),
        (metrics_json({"synthetic": {"attempts": 1}, "attempts": 2}), 2),
        ('{"attempts": 1}', 1),
        ('{"attempts": 3}', 3),
        ('{"response": {}}', None),
        (None, None),
    ],
)
async def test_the_attempts_of_a_run_are_read_from_the_end_of_its_metrics(
    db: AsyncSession, metrics: str | None, attempts: int | None
) -> None:
    """As the server stores them, and as an earlier release did."""
    assert await db.scalar(select(attempts_in(literal(metrics, Text)))) == attempts


@pytest.mark.parametrize("above", [1, 3])
@pytest.mark.parametrize(
    ("every", "seldom"),
    [(10, 86400), (60, 86400), (1, 3600), (60, 60), (86400, 60), (86400, 86400)],
)
async def test_what_is_read_of_the_parents_ends_well_inside_a_decision(
    db: AsyncSession,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    every: int,
    seldom: int,
    above: int,
) -> None:
    """A certificate near its expiry, whose every healthy run counts for it: 200 of them
    under checks that were up all along and are down now."""
    played = await _played(db, wire)
    played.scene.alert.trigger_type = "ssl_cert_expiry"
    played.scene.alert.trigger_config = {"days_before_expiry": [14, 7]}
    child, highest = played.checks["child"], played.checks["parent"]
    child.interval_seconds = seldom
    highest.interval_seconds = every
    now = utc_now()
    played.start = now
    for n in range(above):
        if n:
            higher = make_check(agent_id=child.agent_id, interval_seconds=every)
            db.add(higher)
            await db.flush()
            highest.depends_on_check_id, highest = higher.id, higher
        db.add(
            make_check_result(
                check_id=highest.id,
                agent_id=child.agent_id,
                timestamp=now - timedelta(seconds=1),
                success=False,
            )
        )
    db.add_all(
        make_check_result(
            check_id=child.id,
            agent_id=child.agent_id,
            timestamp=now - timedelta(seconds=seldom * n),
        )
        for n in range(1, 201)
    )
    await db.flush()
    read: list[Failing] = []
    real = ParentOutageCRUD.returns_counted

    async def counted(
        session: AsyncSession, failing: Collection[Failing], *rest: Any
    ) -> dict[tuple[UUID, UUID], int]:
        read.extend(failing)
        return await real(session, failing, *rest)

    monkeypatch.setattr(ParentOutageCRUD, "returns_counted", counted)
    assert await _measured(played, 0, days=5) == []

    assert len(read) == above
    (span,) = {(each.newest - each.oldest).total_seconds() for each in read}
    # The newest ten at the least, and all of them where that is no long read.
    assert span >= 9 * seldom
    assert above * span / every <= max(100_000, above * 9 * seldom / every)
    if above * 200 * seldom / every < 100_000:
        assert span == 200 * seldom


@pytest.mark.parametrize("retried", [True, False], ids=["retried", "flaps"])
@pytest.mark.parametrize("heartbeat", [60, 300, 600])
async def test_an_agents_silence_is_told_whatever_it_heartbeats_at(
    db: AsyncSession, wire: Wire, heartbeat: int, retried: bool
) -> None:
    now = utc_now()
    home = await _agent(db, last_seen=now)
    site = await _agent(
        db,
        last_seen=now - timedelta(seconds=(heartbeat + 60) * 3 + 90),
        heartbeat_interval=heartbeat,
    )
    link = await _check(
        db,
        home,
        last_result_ago=None,
        display_name="link",
        interval_seconds=10,
        timeout_seconds=2,
        retry_attempts=1,
        retry_interval_seconds=1,
    )
    own = await _check(db, site, last_result_ago=None)
    site.depends_on_check_id = link.id
    await _alert(db, "agent_offline", [own], resend_interval_minutes=None)
    db.add_all(
        make_check_result(
            check_id=link.id,
            agent_id=home.id,
            timestamp=now - timedelta(seconds=10 * n + 5),
            success=retried or n % 2 == 1,
            metrics=json.dumps({"attempts": 2 if retried else 1}),
        )
        for n in range(360)
    )
    await db.flush()
    await _evaluate(db)
    assert wire.told() == ["down"]

    # Heard one heartbeat later, it has missed too few to say so.
    site.last_seen = now - timedelta(seconds=(heartbeat + 60) * 3 - 30)
    assert (await ParentOutageCoreService.of_silence(db, site, now)) is not None


@pytest.mark.parametrize("failures", [1, 6], ids=["first", "sixth"])
async def test_a_minute_of_250_checks_under_one_parent_is_decided_well_inside_it(
    db: AsyncSession, wire: Wire, failures: int
) -> None:
    """The parent runs each 10 seconds, its metrics are long, and it is down."""
    scene, checks = await family(
        db, *(f"c{n}" for n in range(250)), failures=1, interval_seconds=10
    )
    (agent,) = scene.agents
    parent = checks.pop("parent")
    now = utc_now()
    await db.execute(
        text(
            "INSERT INTO check_results (id, timestamp, agent_id, check_id, success,"
            " latency_ms, metrics) SELECT gen_random_uuid(),"
            " CAST(:now AS timestamptz) - n * interval '10 seconds', :agent, :check,"
            " n > 60, 5.0, :metrics FROM generate_series(1, 8640) n"
        ),
        {
            "now": now,
            "agent": agent.id,
            "check": parent.id,
            "metrics": json.dumps({"response": {"x": "y" * 3000}, "attempts": 1}),
        },
    )
    for ago in range(failures):
        db.add_all(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                success=False,
                timestamp=now - timedelta(minutes=ago, seconds=1),
            )
            for check in checks.values()
        )
    await db.flush()
    await db.execute(text("ANALYZE check_results"))
    results = list(
        await db.scalars(
            select(CheckResult).where(
                CheckResult.timestamp == now - timedelta(seconds=1),
                CheckResult.check_id != parent.id,
            )
        )
    )
    by_id = {check.id: check for check in checks.values()}
    for result in results:
        await db.refresh(result, ["agent"])
    started = time.monotonic()
    for result in results:
        assert await ParentOutageCoreService.of_result(
            db, by_id[result.check_id], result
        )
    took = time.monotonic() - started
    assert took < 15
