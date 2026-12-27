"""Around a check's two latency limits each event is told once: beside a status alert,
after a cut or a maintenance window, and beside agents that died or are only slow."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.core.latency_threshold import threshold_for
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_decision_model import AgentBacklog
from app.models.alert_model import Alert
from app.schemas.check_result_schema import (
    AgentReportRequest,
    CheckResultCreate,
    ReportDelivery,
)
from app.services.core.check_outage_core_service import CheckOutageCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import (
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check_result,
)
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

OWN = {"metric": "latency_ms", "operator": ">", "check_limit": True}
NUMBER = {"metric": "latency_ms", "operator": ">", "value": 500}

# (minutes ago, latency, how it ended: ok, "limit" or another failure)
Run = tuple[float, float | None, str]


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _scene(
    db: AsyncSession, config: dict[str, Any], *, agents: int = 1, warn: int | None = 500
) -> Scene:
    return await make_scene(
        db,
        agents=agents,
        mode="replicate" if agents > 1 else "manual",
        alert={
            "name": "latency",
            "trigger_type": "threshold",
            "trigger_config": config,
            "notify_on_recovery": True,
        },
        latency_warn_ms=warn,
    )


async def _status(db: AsyncSession, scene: Scene, **over: Any) -> Alert:
    status = make_alert(
        **{
            "name": "status",
            "notify_on_recovery": True,
            "resend_interval_minutes": None,
            **over,
        }
    )
    db.add(status)
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=status.id, check_id=scene.check.id),
            make_alert_notification_mapping(
                alert_id=status.id, notification_provider_id=scene.provider.id
            ),
        ]
    )
    await db.flush()
    return status


async def _send(scene: Scene, *runs: Run, who: int = 0, late: bool = False) -> None:
    now = utc_now()
    check = scene.check
    answer = await CheckResultCoreService.process_agent_report(
        scene.db,
        AgentReportRequest(
            agent_id=scene.agents[who].id,
            checks=[
                CheckResultCreate(
                    timestamp=now - timedelta(minutes=ago),
                    success=how == "ok",
                    latency_ms=latency,
                    error=None if how == "ok" else "failed",
                    error_kind="latency_limit" if how == "limit" else None,
                    error_type="timeout_error" if how == "limit" else None,
                    check_id=str(check.id),
                    display_name=check.display_name,
                    check_type=check.check_type,
                    target=check.target,
                )
                for ago, latency, how in runs
            ],
            delivery=ReportDelivery(stored=late, stored_left=False),
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    await deliver_in(scene.db)


async def _wait_over(db: AsyncSession) -> None:
    past = utc_now() - timedelta(seconds=1)
    await db.execute(update(AgentBacklog).values(late_until=past))
    await deliver_in(db)


def _of(wire: Wire, name: str = "latency") -> list[str]:
    return [str(c.news or "") for _, c in wire.got if c.alert_name == name]


@pytest.mark.parametrize("status", [False, True], ids=["alone", "beside-status"])
@pytest.mark.parametrize("cut", [False, True], ids=["live", "cut"])
async def test_a_numeric_alerts_end_in_a_cut_before_a_latency_failure(
    db: AsyncSession, wire: Wire, cut: bool, status: bool
) -> None:
    scene = await _scene(db, NUMBER, warn=None)
    if status:
        await _status(db, scene)
    await _send(scene, (60, 700.0, "ok"))
    between: list[Run] = [(50, 5.0, "ok"), (45, 5.0, "ok")]
    for runs in [between] if cut else [[run] for run in between]:
        await _send(scene, *runs, late=cut)
    await _send(scene, (2, 1200.0, "limit"))
    await _wait_over(db)
    assert "LATENCY OK" in _of(wire), _of(wire)
    await _send(scene, (1, 700.0, "ok"))
    # Slow, over, and slow once more (alone, the failure is the second slowness).
    assert len(_of(wire)) == 3, _of(wire)


@pytest.mark.parametrize("status", [False, True], ids=["alone", "beside-status"])
async def test_a_numeric_alerts_end_in_a_window_before_a_latency_failure(
    db: AsyncSession, wire: Wire, status: bool
) -> None:
    scene = await _scene(db, NUMBER, warn=None)
    if status:
        await _status(db, scene)
    await _send(scene, (90, 700.0, "ok"))
    assert _of(wire) == ["SLOW"]
    window = await open_window(db, checks=[scene.check.id])
    await _send(scene, (40, 5.0, "ok"))
    await _send(scene, (5, 1200.0, "limit"))
    await close_window(db, window, ago=3)
    await _send(scene, (1, 1200.0, "limit"))
    await release_in(db)
    await _send(scene, (0.5, 700.0, "ok"))
    assert "LATENCY OK" in _of(wire), _of(wire)
    assert len(_of(wire)) == 3, _of(wire)


@pytest.mark.parametrize("quiet", [None, "snooze", "disable"])
async def test_silencing_the_status_alert_tells_the_same_outage_no_second_time(
    db: AsyncSession, wire: Wire, quiet: str | None
) -> None:
    scene = await _scene(db, NUMBER, warn=None)
    status = await _status(db, scene)
    await _send(scene, (5, 1200.0, "limit"))
    assert [c.alert_name for _, c in wire.got] == ["status"]
    if quiet == "snooze":
        await db.execute(
            update(AlertCheckMapping)
            .where(AlertCheckMapping.alert_id == status.id)
            .values(snoozed_until=utc_now() + timedelta(hours=2))
            .execution_options(synchronize_session="fetch")
        )
    elif quiet == "disable":
        status.is_enabled = False
        await db.flush()
    await _send(scene, (4, 1200.0, "limit"))
    assert [c.alert_name for _, c in wire.got] == ["status"]


@pytest.mark.parametrize("sibling", [5.0, 700.0], ids=["fast", "slow"])
async def test_one_agent_past_the_limit_and_one_slow_is_down_once(
    db: AsyncSession, wire: Wire, sibling: float
) -> None:
    scene = await _scene(db, NUMBER, agents=2, warn=None)
    await _status(db, scene)
    await _send(scene, (3, 1200.0, "limit"), who=0)
    await _send(scene, (2, sibling, "ok"), who=1)
    said = [(c.alert_name, str(c.news or "DOWN")) for _, c in wire.got]
    assert [each for each in said if each[1] == "DOWN"] == [("status", "DOWN")], said


@pytest.mark.parametrize("dead", [False, True])
async def test_a_latency_failure_is_told_though_a_dead_agent_failed_before(
    db: AsyncSession, wire: Wire, dead: bool
) -> None:
    scene = await _scene(db, NUMBER, agents=2, warn=None)
    await _status(db, scene)
    await _send(scene, (180, None if dead else 5.0, "bad" if dead else "ok"), who=1)
    await _send(scene, (3, 5.0, "ok"))
    before = len(wire.got)
    await _send(scene, (2, 1200.0, "limit"))
    assert len(wire.got) > before


@pytest.mark.parametrize("dead", [False, True])
async def test_a_limit_taken_off_ends_it_beside_a_dead_agent(
    db: AsyncSession, wire: Wire, dead: bool
) -> None:
    scene = await _scene(db, OWN, agents=2)
    await _send(scene, (180, None if dead else 5.0, "bad" if dead else "ok"), who=1)
    await _send(scene, (5, 900.0, "ok"))
    assert _of(wire) == ["SLOW"]
    scene.check.latency_warn_ms = None
    await db.flush()
    await _send(scene, (4, 900.0, "ok"))
    assert _of(wire) == ["SLOW", "LATENCY OK"]
    scene.check.latency_warn_ms = 500
    await db.flush()
    await _send(scene, (3, 900.0, "ok"))
    assert _of(wire) == ["SLOW", "LATENCY OK", "SLOW"]


@pytest.mark.parametrize("blip", [False, True])
async def test_an_end_in_a_cut_with_a_sibling_down_since_before_it(
    db: AsyncSession, wire: Wire, blip: bool
) -> None:
    scene = await _scene(db, OWN, agents=2)
    await _send(scene, (63, 5.0, "ok"), who=1)
    await _send(scene, (62, 900.0, "ok"))
    if blip:
        await _send(scene, (61, None, "bad"), who=1)
    # The agent is cut off from here; its sibling reports on.
    await _send(scene, (60, 900.0, "ok"))
    await _send(scene, (50, 5.0, "ok"), who=1)
    await _send(scene, (3, 5.0, "ok"), who=1)
    await _send(scene, (55, 5.0, "ok"), (40, 5.0, "ok"), late=True)
    await _send(scene, (2, 900.0, "ok"))
    await _wait_over(db)
    assert _of(wire) == ["SLOW", "LATENCY OK", "SLOW"]


@pytest.mark.parametrize("last", ["ok", "bad", "slow"])
async def test_an_end_in_a_cut_beside_a_dead_agent(
    db: AsyncSession, wire: Wire, last: str
) -> None:
    scene = await _scene(db, OWN, agents=2)
    word: Run = {
        "ok": (300, 5.0, "ok"),
        "bad": (300, 30.0, "bad"),
        "slow": (300, 900.0, "ok"),
    }[last]
    await _send(scene, word, who=1)
    first = len(_of(wire))
    await _send(scene, (60, 900.0, "ok"))
    await _send(scene, (50, 5.0, "ok"), (45, 5.0, "ok"), late=True)
    await _send(scene, (2, 900.0, "ok"))
    await _wait_over(db)
    assert _of(wire)[-2:] == ["LATENCY OK", "SLOW"], (first, _of(wire))


@pytest.mark.parametrize(
    "config",
    [
        {"consecutive_failures": 3},
        {"on_status": None},
        {"on_status": ["error"], "consecutive_failures": "3"},
    ],
    ids=["control", "null-status", "text-count"],
)
async def test_a_broken_status_alert_does_not_silence_the_latency_alert(
    db: AsyncSession, wire: Wire, config: dict[str, Any]
) -> None:
    scene = await _scene(db, NUMBER, warn=None)
    await _status(db, scene, trigger_config=config)
    await _send(scene, (3, 1200.0, "limit"))
    assert len(_of(wire)) == 1


async def test_a_held_slowness_that_ended_down_then_fast_is_never_told(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, OWN)
    window = await open_window(db, checks=[scene.check.id])
    await _send(scene, (30, 900.0, "ok"))
    await _send(scene, (10, 6000.0, "limit"))
    await close_window(db, window, ago=5)
    await _send(scene, (4, 6000.0, "limit"))
    await release_in(db)
    await _send(scene, (3, 5.0, "ok"))
    assert _of(wire) == []
    await _send(scene, (2, 900.0, "ok"))
    await _send(scene, (1, 5.0, "ok"))
    assert _of(wire) == ["SLOW", "LATENCY OK"]


async def test_with_recovery_off_each_slowness_is_told_once(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, OWN)
    scene.alert.notify_on_recovery = False
    await db.flush()
    for ago, ms, how in [
        (9, 900.0, "ok"),
        (8, 1200.0, "limit"),
        (7, 900.0, "ok"),
        (6, 5.0, "ok"),
        (5, 900.0, "ok"),
    ]:
        await _send(scene, (ago, ms, how))
    assert _of(wire) == ["SLOW", "SLOW"]


@pytest.mark.parametrize("value", [300, 700, 3000], ids=["below", "between", "above"])
async def test_all_three_alerts_over_a_jump(
    db: AsyncSession, wire: Wire, value: int
) -> None:
    """Fast, past the failing limit, slow, fast: warn 500, fail 1000."""
    scene = await _scene(db, {**NUMBER, "value": value})
    await _status(db, scene)
    own = await _status(
        db, scene, name="own", trigger_type="threshold", trigger_config=OWN
    )
    assert own.trigger_config == OWN
    for ago, ms, how in [
        (9, 5.0, "ok"),
        (8, 6000.0, "limit"),
        (7, 6000.0, "limit"),
        (6, 800.0, "ok"),
        (5, 800.0, "ok"),
        (4, 5.0, "ok"),
    ]:
        await _send(scene, (ago, ms, how))
    assert _of(wire, "own") == ["SLOW", "LATENCY OK"]
    assert len(_of(wire, "status")) == 2
    assert _of(wire) == ([] if value == 3000 else ["SLOW", "LATENCY OK"])


@pytest.mark.parametrize("failed_at", [58, 59.5], ids=["in-the-cut", "before-it"])
async def test_the_moment_of_an_end_with_a_sibling_down(
    db: AsyncSession, failed_at: float
) -> None:
    """The cut begins 59 minutes ago; the sibling's failure carries no latency."""
    scene = await _scene(db, OWN, agents=2)
    now = utc_now()
    for who, ago, latency in [
        (1, 61, 5.0),
        (0, 60, 900.0),
        (1, failed_at, None),
        (0, 57, 5.0),
        (1, 50, 5.0),
    ]:
        db.add(
            make_check_result(
                check_id=scene.check.id,
                agent_id=scene.agents[who].id,
                success=latency is not None,
                latency_ms=latency,
                timestamp=now - timedelta(minutes=ago),
            )
        )
    await db.flush()
    found = await CheckOutageCoreService.first_up_between(
        db,
        scene.check,
        now - timedelta(minutes=59),
        now,
        threshold_for(OWN, scene.check.latency_warn_ms),
    )
    assert found is not None
    assert round((now - found.timestamp).total_seconds() / 60) == 50


@pytest.mark.parametrize("blip", [False, True])
async def test_an_end_in_a_cut_with_a_sibling_down_as_it_began(
    db: AsyncSession, wire: Wire, blip: bool
) -> None:
    scene = await _scene(db, OWN, agents=2)
    await _send(scene, (63, 5.0, "ok"), who=1)
    await _send(scene, (62, 900.0, "ok"))
    if blip:
        await _send(scene, (61, None, "bad"), who=1)
    await _send(scene, (50, 5.0, "ok"), who=1)
    await _send(scene, (55, 5.0, "ok"), (52, 5.0, "ok"), (20, 900.0, "ok"), late=True)
    await _wait_over(db)
    await _send(scene, (2, 900.0, "ok"))
    assert _of(wire) == ["SLOW", "LATENCY OK", "SLOW"]
