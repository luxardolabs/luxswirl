"""Maintenance windows beside the rules that decide a notification without a result of
its own, or on more than a check's status: silences, a cut-off agent's backlog, slow
answers, certificates, heartbeats, snoozes."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core import rate_limit
from app.core.datetime_utils import utc_now
from app.models.agent_model import Agent
from app.models.enum_model import AlertNews
from app.models.maintenance_window_model import MaintenanceWindow
from app.models.notification_log_model import NotificationLog
from app.schemas.check_result_schema import AgentReportSubmission
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import Scene, Wire, make_scene, open_wire
from fixtures.heartbeats import job_call, make_heartbeat, watch_all
from fixtures.maintenance import (
    close_window,
    holds,
    open_window,
    release_in,
    wait_out,
)
from fixtures.outbox import deliver_in
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


async def _send(
    scene: Scene,
    who: Agent,
    *runs: tuple[float, bool | float],
    late: bool = False,
    left: bool = False,
    days: int | None = None,
) -> None:
    """One report as the agent sends it: each run how many minutes ago, and whether it
    passed (a number: passed, in that many ms); with a certificate good for `days`."""
    now = utc_now()
    metrics: dict[str, Any] = {}
    if days is not None:
        expires = now + timedelta(days=days, hours=1)
        metrics = {
            "response": {
                "ssl_certificate": {
                    "expiration_date": expires.strftime("%b %d %H:%M:%S %Y GMT"),
                    "days_until_expiration": days,
                }
            }
        }
    answer = await CheckResultCoreService.process_agent_submission(
        scene.db,
        AgentReportSubmission.model_validate(
            {
                "agent_id": str(who.id),
                "timestamp": now.isoformat(),
                "stored": late,
                "stored_left": left,
                "late_through": None,
                "checks": [
                    {
                        "timestamp": (now - timedelta(minutes=ago)).isoformat(),
                        "success": ok is not False,
                        "latency_ms": None if ok is False else float(ok) * 5,
                        "error": "timeout" if ok is False else None,
                        "check_id": str(scene.check.id),
                        "display_name": scene.check.display_name,
                        "check_type": "ping",
                        "target": "192.0.2.10",
                        "metrics": metrics,
                    }
                    for ago, ok in runs
                ],
            }
        ),
        verified_key_hash=None,
    )
    assert answer["results_processed"] == len(runs), answer
    await deliver_in(scene.db)


def _news(wire: Wire) -> list[str | None]:
    return [context.news for _, context in wire.got]


# ── Silences ─────────────────────────────────────────────────────────────────

SILENT = {"trigger_type": "no_data", "trigger_config": {"missed_intervals": 3}}
OFFLINE = {"trigger_type": "agent_offline", "trigger_config": {"missed_intervals": 3}}


async def _pass(db: AsyncSession, *, later: float = 1) -> None:
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=later))


async def _seen(scene: Scene, minutes_ago: float) -> None:
    for agent in scene.agents:
        agent.last_seen = utc_now() - timedelta(minutes=minutes_ago)
    await scene.db.flush()


async def _silence(scene: Scene, kind: str, minutes_ago: float) -> None:
    """Have what the alert watches last heard of `minutes_ago`."""
    if kind == "agent":
        await _seen(scene, minutes_ago)
        return
    await _seen(scene, 0)
    if minutes_ago:
        scene.check.created_at = utc_now() - timedelta(days=1)
        await scene.db.flush()
    else:
        await _send(scene, scene.agents[0], (0, True))


@pytest.mark.parametrize("kind", ["agent", "check"])
@pytest.mark.parametrize("named", ["agent", "tag"])
async def test_a_silence_inside_is_never_told_and_one_at_the_end_is_once(
    db: AsyncSession, wire: Wire, kind: str, named: str
) -> None:
    scene = await make_scene(db, alert=OFFLINE if kind == "agent" else SILENT)
    agent = scene.agents[0]
    agent.tags = ["rack-1"]
    window = await open_window(
        db,
        **({"agents": [agent.id]} if named == "agent" else {"tags": ["rack-1"]}),
    )
    await _silence(scene, kind, 30)
    await _pass(db)
    await _pass(db)
    assert wire.got == []
    assert await holds(db, still=True) == ["patch night"]
    assert await db.scalar(select(func.count()).select_from(NotificationLog)) == 0

    if kind == "agent":
        await _silence(scene, kind, 0)
        await _pass(db)
        assert await holds(db, still=True) == []
        await _silence(scene, kind, 30)
        await _pass(db)
    await close_window(db, window)
    await _pass(db)
    await wait_out(db, heard=kind == "check")
    await _pass(db)
    await _pass(db)
    assert wire.told() == ["down"]


async def test_an_agent_told_offline_before_is_told_back_after(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert=OFFLINE)
    await _silence(scene, "agent", 90)
    await _pass(db)
    assert wire.told() == ["down"]
    window = await open_window(db, agents=[scene.agents[0].id])
    scene.agents[0].last_seen = utc_now() + timedelta(seconds=1)
    await db.flush()
    await _pass(db)
    assert wire.told() == ["down"]
    await close_window(db, window)
    await _pass(db)
    assert wire.told() == ["down", "up"]


async def test_an_agents_notice_not_yet_delivered_is_held(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert=OFFLINE)
    await _silence(scene, "agent", 90)
    await SilenceAlertCoreService.evaluate(db)
    window = await open_window(db, agents=[scene.agents[0].id])
    await deliver_in(db)
    assert wire.got == []
    # It comes back inside the window: nobody was told it had gone.
    scene.agents[0].last_seen = utc_now() + timedelta(seconds=1)
    await close_window(db, window)
    await _pass(db, later=10)
    await _pass(db, later=20)
    assert wire.got == []


async def test_a_check_gone_silent_with_its_covered_agent_records_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert=SILENT)
    scene.check.created_at = utc_now() - timedelta(days=1)
    await open_window(db, agents=[scene.agents[0].id])
    await _seen(scene, 30)
    await _pass(db)
    assert await db.scalar(select(func.count()).select_from(NotificationLog)) == 0


async def test_an_agent_is_not_covered_by_a_window_on_its_check(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db, alert=OFFLINE)
    await open_window(db, checks=[scene.check.id])
    await _silence(scene, "agent", 30)
    await _pass(db)
    assert wire.told() == ["down"]


# ── A cut-off agent's backlog ────────────────────────────────────────────────


@pytest.mark.parametrize("order", ["live-first", "stored-first"])
@pytest.mark.parametrize("back", ["inside", "after"])
async def test_a_backlog_that_spans_the_window(
    db: AsyncSession, wire: Wire, order: str, back: str
) -> None:
    """Told down before it was cut off, up and down again inside the window, down now:
    the first gets its end and the one going on is told, once the window is over."""
    scene = await make_scene(db)
    agent = scene.agents[0]
    await _send(scene, agent, (90, False))
    window = await open_window(db, checks=[scene.check.id])
    if back == "after":
        await close_window(db, window)
    stored = [(50, False), (40, True), (30, False)]
    if order == "live-first":
        await _send(scene, agent, (0, False), left=True)
    await _send(scene, agent, *stored, late=True)
    if order == "stored-first":
        await _send(scene, agent, (0, False))
    if back == "inside":
        assert wire.told() == ["down"]
        await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]


async def test_a_backlog_over_inside_the_window_sends_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    agent = scene.agents[0]
    window = await open_window(db, checks=[scene.check.id])
    await close_window(db, window)
    await _send(scene, agent, (30, False), (20, True), late=True)
    await _send(scene, agent, (0, True))
    await release_in(db)
    assert wire.told() == []


# ── Slow answers and certificates ────────────────────────────────────────────

SLOW = {
    "trigger_type": "threshold",
    "trigger_config": {"metric": "latency_ms", "operator": ">", "value": 1000},
}
CERTIFICATE = {
    "trigger_type": "ssl_cert_expiry",
    "trigger_config": {"days_thresholds": [30, 14, 7]},
}


@pytest.mark.parametrize("mode", ["manual", "replicate"])
async def test_slow_answers_are_told_after_what_still_is(
    db: AsyncSession, wire: Wire, mode: str
) -> None:
    scene = await make_scene(db, mode=mode, alert=SLOW)
    agent = scene.agents[0]
    window = await open_window(db, checks=[scene.check.id])
    await _send(scene, agent, (30, 1000.0))
    await _send(scene, agent, (29, True))
    assert await holds(db, still=True) == []
    await _send(scene, agent, (28, 1000.0))
    await close_window(db, window)
    await release_in(db)
    assert _news(wire) == [AlertNews.SLOW]
    await _send(scene, agent, (0, True))
    assert _news(wire) == [AlertNews.SLOW, AlertNews.LATENCY_OK]


async def test_a_covered_agents_failure_is_not_in_a_siblings_slow_news(
    db: AsyncSession, wire: Wire
) -> None:
    """The mail about slow answers would say that the check is down."""
    scene = await make_scene(db, agents=2, mode="replicate", alert=SLOW)
    covered, other = scene.agents
    await open_window(db, agents=[covered.id])
    await _send(scene, covered, (2, False))
    await _send(scene, other, (1, 1000.0))
    assert _news(wire) == [AlertNews.SLOW]


@pytest.mark.parametrize("renewed", [True, False])
async def test_a_certificate_told_before_and_changed_inside(
    db: AsyncSession, wire: Wire, renewed: bool
) -> None:
    scene = await make_scene(db, alert=CERTIFICATE)
    agent = scene.agents[0]
    await _send(scene, agent, (90, True), days=20)
    window = await open_window(db, checks=[scene.check.id])
    await _send(scene, agent, (30, True), days=90 if renewed else 10)
    assert _news(wire) == [AlertNews.CERTIFICATE]
    await close_window(db, window)
    await release_in(db)
    after = AlertNews.CERTIFICATE_OK if renewed else AlertNews.CERTIFICATE
    assert _news(wire) == [AlertNews.CERTIFICATE, after]


# ── Heartbeats and snoozes ───────────────────────────────────────────────────


async def test_a_heartbeat_counts_as_any_check(db: AsyncSession, wire: Wire) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(db, tags=["backup"])
    window = await open_window(db, tags=["backup"])
    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await deliver_in(db)
    assert wire.told() == []
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == ["down"]


async def test_a_snooze_beside_a_window_holds_nothing_of_the_windows(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await open_window(db, checks=[scene.check.id])
    await AlertCoreService.snooze_alert_check(db, scene.alert.id, scene.check.id, 15)
    await _send(scene, scene.agents[0], (30, False))
    assert wire.told() == []
    assert await holds(db) == []


async def _alert_off(scene: Scene, how: str) -> None:
    if how == "alert":
        scene.alert.is_enabled = False
    else:
        scene.check.enabled = False
    await scene.db.flush()


@pytest.mark.parametrize("how", ["alert", "check"])
async def test_nothing_is_told_of_what_was_switched_off_meanwhile(
    db: AsyncSession, wire: Wire, how: str
) -> None:
    scene = await make_scene(db)
    window: MaintenanceWindow = await open_window(db, checks=[scene.check.id])
    await _send(scene, scene.agents[0], (30, False))
    await _alert_off(scene, how)
    await close_window(db, window)
    await release_in(db)
    assert wire.told() == []
    # A check switched off is judged when it runs again.
    owed = ["patch night"] if how == "check" else []
    assert await holds(db, still=True) == owed


async def test_a_payload_that_names_no_agent_stops_no_delivery(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(db)
    await scene.store(scene.agents[0], utc_now(), False)
    await SilenceAlertCoreService.evaluate(db)
    await open_window(db, tags=["elsewhere"])
    from_afar = NotificationLog(
        alert_id=scene.alert.id,
        notification_provider_id=scene.provider.id,
        check_id=UUID(int=7),
        status="pending",
        payload={"agent_id": "no id"},
        notification_hash="status:down",
        sent_at=utc_now(),
        next_attempt_at=utc_now(),
    )
    db.add(from_afar)
    await db.flush()
    await deliver_in(db)
    assert wire.told() == ["down"]
    assert from_afar.status == "failed"
