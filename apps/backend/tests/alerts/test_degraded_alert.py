"""A Latency Threshold alert set to each check's own limit tells of a degraded check
once, and of its end; a failing check is a status alert's to tell of, not its."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.datetime_utils import utc_now
from app.core.latency_threshold import threshold_for
from app.models.alert_decision_model import AgentBacklog
from app.models.alert_model import Alert
from app.models.enum_model import AlertTriggerType
from app.models.notification_provider_model import NotificationProvider
from app.schemas.alert_trigger_config_schema import normalized_trigger_config
from app.schemas.check_result_schema import (
    AgentReportRequest,
    CheckResultCreate,
    ReportDelivery,
)
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.check_outage_core_service import CheckOutageCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.factories import (
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check_result,
    make_notification_provider,
)
from fixtures.maintenance import close_window, open_window, release_in
from fixtures.outbox import deliver_in
from fixtures.web_client import web_client_as
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

START = utc_now() - timedelta(hours=5)
OWN = {"metric": "latency_ms", "operator": ">", "check_limit": True}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _scene(db: AsyncSession, *, agents: int = 1, warn: int | None = 500) -> Scene:
    return await make_scene(
        db,
        agents=agents,
        mode="replicate" if agents > 1 else "manual",
        alert={
            "name": "own limit",
            "trigger_type": "threshold",
            "trigger_config": OWN,
            "notify_on_recovery": True,
        },
        latency_warn_ms=warn,
    )


async def _ran(
    scene: Scene,
    minute: int,
    latency: float | None,
    *,
    ok: bool = True,
    who: int = 0,
    **over: Any,
) -> None:
    result = make_check_result(
        check_id=scene.check.id,
        agent_id=scene.agents[who].id,
        success=ok,
        latency_ms=latency,
        timestamp=START + timedelta(minutes=minute),
        **over,
    )
    scene.db.add(result)
    await scene.db.flush()
    await AlertEvaluationCoreService.evaluate_check_result(scene.db, result)
    await deliver_in(scene.db)


def _news(wire: Wire) -> list[tuple[str, str]]:
    return [(c.alert_name, str(c.news or "")) for _, c in wire.got]


async def test_a_degraded_check_is_told_once_and_its_end(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    for minute, latency in enumerate([40.0, 900.0, 950.0, 40.0, 30.0]):
        await _ran(scene, minute, latency)

    assert _news(wire) == [("own limit", "SLOW"), ("own limit", "LATENCY OK")]


async def test_a_check_that_goes_from_slow_to_down_is_told_down_by_its_status_alert(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    status = make_alert(name="status", notify_on_recovery=True)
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
    await _ran(scene, 0, 900.0)
    await _ran(scene, 1, 6000.0, ok=False)
    await _ran(scene, 2, 6000.0, ok=False)
    await _ran(scene, 3, 900.0)
    await _ran(scene, 4, 40.0)

    assert [name for name, _ in _news(wire)] == [
        "own limit",
        "status",
        "status",
        "own limit",
    ]
    assert _news(wire)[-1] == ("own limit", "LATENCY OK")


async def _status_alert(
    db: AsyncSession,
    scene: Scene,
    *,
    to: NotificationProvider | None = None,
    **over: Any,
) -> None:
    status = make_alert(name="status", notify_on_recovery=True, **over)
    db.add(status)
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=status.id, check_id=scene.check.id),
            make_alert_notification_mapping(
                alert_id=status.id,
                notification_provider_id=(to or scene.provider).id,
            ),
        ]
    )
    await db.flush()


NUMBER = {"metric": "latency_ms", "operator": ">", "value": 500}


@pytest.mark.parametrize("before", [40.0, 700.0])
async def test_a_run_past_the_failing_limit_is_told_once_beside_a_latency_alert(
    db: AsyncSession, wire: Wire, before: float
) -> None:
    """The alert goes by a number of its own; the check fails past its limit."""
    scene = await _scene(db, warn=None)
    scene.alert.trigger_config = NUMBER
    await _status_alert(db, scene)
    await _ran(scene, 0, before)
    slow_first = [("own limit", "SLOW")] if before > 500 else []
    assert _news(wire) == slow_first

    for minute in (1, 2):
        await _ran(scene, minute, 1200.0, ok=False, error_kind="latency_limit")
    assert _news(wire) == [*slow_first, ("status", "")]
    # Up, and still slow: news of its own when it was not told before.
    await _ran(scene, 3, 700.0)
    await _ran(scene, 4, 40.0)
    assert sorted(_news(wire)) == sorted(
        [("status", "")] * 2 + [("own limit", "SLOW"), ("own limit", "LATENCY OK")]
    )


@pytest.mark.parametrize(
    "status",
    [
        None,
        {"is_enabled": False},
        {"trigger_config": {"on_status": ["error"], "consecutive_failures": 3}},
    ],
    ids=["none", "off", "third-failure"],
)
async def test_a_run_past_the_failing_limit_is_the_latency_alerts_when_no_other_tells(
    db: AsyncSession, wire: Wire, status: dict[str, Any] | None
) -> None:
    scene = await _scene(db, warn=None)
    scene.alert.trigger_config = NUMBER
    if status is not None:
        await _status_alert(db, scene, **status)
    await _ran(scene, 0, 1200.0, ok=False, error_kind="latency_limit")

    assert [name for name, _ in _news(wire)] == ["own limit"]


async def test_a_status_alert_to_others_takes_no_news_from_a_latency_alert(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, warn=None)
    scene.alert.trigger_config = NUMBER
    others = make_notification_provider(friendly_name="others")
    db.add(others)
    await db.flush()
    await _status_alert(db, scene, to=others)
    await _ran(scene, 0, 1200.0, ok=False, error_kind="latency_limit")

    assert "own limit" in [name for name, _ in _news(wire)]


@pytest.mark.parametrize("still", [True, False])
async def test_a_degraded_check_in_a_maintenance_window_is_told_after_what_it_still_is(
    db: AsyncSession, wire: Wire, still: bool
) -> None:
    scene = await _scene(db)
    window = await open_window(db, checks=[scene.check.id])
    await _reports(scene, [(30, 900.0)])
    await _reports(scene, [(20, 900.0 if still else 40.0)])
    assert wire.got == []

    await close_window(db, window)
    await release_in(db)
    assert [news for _, news in _news(wire)] == (["SLOW"] if still else [])
    await _reports(scene, [(0, 40.0)])
    assert [news for _, news in _news(wire)] == (
        ["SLOW", "LATENCY OK"] if still else []
    )


async def test_a_covered_agent_that_fails_hides_no_slow_sibling_and_holds_the_end(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, agents=2)
    window = await open_window(db, agents=[scene.agents[0].id])
    await _reports(scene, [(8, None)], who=0)
    await _reports(scene, [(7, 900.0)], who=1)
    assert [news for _, news in _news(wire)] == ["SLOW"]
    await _reports(scene, [(5, 40.0)], who=1)
    assert [news for _, news in _news(wire)] == ["SLOW"]

    await close_window(db, window, ago=4)
    await _reports(scene, [(1, 40.0)], who=0)
    await release_in(db)
    assert [news for _, news in _news(wire)] == ["SLOW", "LATENCY OK"]


async def test_a_failure_with_a_latency_is_not_told_as_slow(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    await _ran(scene, 0, 6000.0, ok=False)
    await _ran(scene, 1, 40.0)

    assert wire.got == []


async def test_one_slow_agent_is_one_notice_until_every_one_is_back(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, agents=2)
    for minute in range(0, 6, 2):
        await _ran(scene, minute, 900.0, who=0)
        await _ran(scene, minute + 1, 40.0, who=1)
    assert [news for _, news in _news(wire)] == ["SLOW"]

    await _ran(scene, 6, 40.0, who=0)

    assert [news for _, news in _news(wire)] == ["SLOW", "LATENCY OK"]


async def test_a_limit_taken_off_ends_it_and_a_check_with_none_is_never_told_of(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db)
    await _ran(scene, 0, 900.0)
    scene.check.latency_warn_ms = None
    await db.flush()
    await _ran(scene, 1, 900.0)
    await _ran(scene, 2, 90_000.0)

    assert [news for _, news in _news(wire)] == ["SLOW", "LATENCY OK"]


@pytest.mark.parametrize(
    ("config", "why"),
    [
        ({}, "one of the two"),
        ({"value": 5.0, "check_limit": True}, "one of the two"),
        ({"check_limit": True, "operator": "<"}, "its operator is"),
        ({"check_limit": False}, "check_limit"),
    ],
)
def test_a_config_names_one_limit(config: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        normalized_trigger_config(AlertTriggerType.THRESHOLD, config)


def test_a_config_is_stored_as_it_is_read() -> None:
    for config in (OWN, {"metric": "latency_ms", "operator": ">", "value": 5.0}):
        stored = normalized_trigger_config(AlertTriggerType.THRESHOLD, config)
        assert stored == config


async def test_the_web_form_makes_shows_and_changes_it(db: AsyncSession) -> None:
    async with web_client_as(db, "editor") as web:
        made = await web.post(
            "/alerts/create",
            data={
                "name": "degraded",
                "trigger_type": "threshold",
                "trigger_threshold_metric": "latency_ms",
                "trigger_threshold_limit": "check",
                "is_global": "true",
            },
        )
        assert made.status_code == 200, made.text[:300]
        alert = (
            await db.execute(select(Alert).where(Alert.name == "degraded"))
        ).scalar_one()
        assert alert.trigger_config == OWN

        form = (await web.get(f"/alerts/{alert.id}/edit-form")).text
        assert '<option value="check" selected>' in form
        assert re.search(r'<label[^>]*for="trigger_threshold_limit"', form)

        number = {
            "name": "degraded",
            "trigger_threshold_metric": "latency_ms",
            "trigger_threshold_limit": "value",
            "trigger_threshold_operator": ">=",
            "trigger_threshold_value": "250",
        }
        changed = await web.post(f"/alerts/{alert.id}/update", data=number)
        assert changed.status_code == 200, changed.text[:300]

    await db.refresh(alert)
    assert alert.trigger_config == {
        "metric": "latency_ms",
        "operator": ">=",
        "value": 250,
    }


# ── late results, and agents that stopped ────────────────────────────────────


async def _reports(
    scene: Scene,
    runs: list[tuple[float, float | None]],
    *,
    who: int = 0,
    late: bool = False,
) -> None:
    """Runs (minutes ago, latency; None fails) as an agent reports them, those of a cut
    read back from its disk."""
    now = utc_now()
    check = scene.check
    answer = await CheckResultCoreService.process_agent_report(
        scene.db,
        AgentReportRequest(
            agent_id=scene.agents[who].id,
            checks=[
                CheckResultCreate(
                    timestamp=now - timedelta(minutes=ago),
                    success=latency is not None,
                    latency_ms=latency,
                    error=None if latency is not None else "timeout",
                    check_id=str(check.id),
                    display_name=check.display_name,
                    check_type=check.check_type,
                    target=check.target,
                )
                for ago, latency in runs
            ],
            delivery=ReportDelivery(stored=late, stored_left=False),
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    await deliver_in(scene.db)


@pytest.mark.parametrize("cut", [False, True])
async def test_an_end_before_the_check_went_down_is_told(
    db: AsyncSession, wire: Wire, cut: bool
) -> None:
    """Slow, fast again, then down and slow once more: alike when the agent was cut off
    for the part between."""
    scene = await _scene(db)
    await _reports(scene, [(60, 900.0)])
    between: list[tuple[float, float | None]] = [(50, 5.0), (45, 5.0)]
    for runs in [between] if cut else [[run] for run in between]:
        await _reports(scene, runs, late=cut)
    await _reports(scene, [(2, None)])
    # The wait of the late results for a newer one is over.
    past = utc_now() - timedelta(seconds=1)
    await db.execute(update(AgentBacklog).values(late_until=past))
    await deliver_in(db)
    await _reports(scene, [(1, 900.0)])

    assert [news for _, news in _news(wire)] == ["SLOW", "LATENCY OK", "SLOW"]


@pytest.mark.parametrize("last", [5.0, None])
async def test_an_agent_that_died_failing_does_not_hide_a_slow_check(
    db: AsyncSession, wire: Wire, last: float | None
) -> None:
    """It no longer counts in what the pages show, nor in what the alert goes by."""
    scene = await _scene(db, agents=2)
    await _reports(scene, [(180, last)], who=1)
    await _reports(scene, [(2, 5.0)])
    await _reports(scene, [(1, 900.0)])

    assert [news for _, news in _news(wire)] == ["SLOW"]


async def test_an_agent_that_died_slow_does_not_hold_the_end_back(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await _scene(db, agents=2)
    await _reports(scene, [(180, 900.0)], who=1)
    assert [news for _, news in _news(wire)] == ["SLOW"]
    await _reports(scene, [(1, 5.0)])

    assert [news for _, news in _news(wire)] == ["SLOW", "LATENCY OK"]


async def test_the_moment_an_end_is_read_at_is_never_one_an_agent_was_down_at(
    db: AsyncSession,
) -> None:
    """One agent is slow and then fast; the other failed meanwhile and passed later:
    the check was up and fast only from then."""
    scene = await _scene(db, agents=2)
    now = utc_now()
    for who, ago, latency in [
        (1, 61, 5.0),
        (0, 60, 900.0),
        (1, 58, None),
        (0, 55, 5.0),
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
    assert found.timestamp == now - timedelta(minutes=50)
