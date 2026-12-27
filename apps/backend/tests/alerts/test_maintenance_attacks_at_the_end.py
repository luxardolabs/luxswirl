"""What two more attackers found in maintenance windows: in the first minute after one, in
what is put off, and beside certificates, silences and rate limits."""

from __future__ import annotations

import importlib.util
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.check_result_model import CheckResult
from app.models.enum_model import MaintenanceWindowKind
from app.models.maintenance_window_model import MaintenanceHold
from app.models.notification_log_model import NotificationLog
from app.schemas.alert_schema import AlertUpdate
from app.schemas.check_schema import CheckUpdate
from app.schemas.maintenance_window_schema import MaintenanceWindowUpdate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.maintenance_cover_core_service import schedule_of
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import FIRST, Scene, Wire, make_scene, open_wire
from fixtures.factories import make_agent, make_alert_check_mapping, make_check
from fixtures.heartbeats import (
    make_heartbeat,
    minute_pass,
    set_calls,
    stored_result,
    watch_all,
)
from fixtures.maintenance import (
    close_window,
    holds,
    look_in,
    open_window,
    release_in,
    wait_out,
)
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SSL = {"trigger_type": "ssl_cert_expiry", "trigger_config": {"days_thresholds": [30]}}


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _run(
    scene: Scene, ago: float, ok: bool, who: Any = None, ms: float | None = None
) -> None:
    at = utc_now() - timedelta(minutes=ago)
    await scene.store(who or scene.agents[0], at, ok)
    if ms is not None:
        await _set(scene, at, latency_ms=ms)
    await deliver_in(scene.db)


async def _set(scene: Scene, at: Any, **values: Any) -> None:
    await scene.db.execute(
        update(CheckResult).where(CheckResult.timestamp == at).values(**values)
    )
    for row in list(scene.db.identity_map.values()):
        if isinstance(row, CheckResult):
            scene.db.expire(row)


async def _cert(
    scene: Scene, who: Any, ago: float, days: int | None, ok: bool = True
) -> None:
    at = utc_now() - timedelta(minutes=ago)
    await scene.store(who, at, ok)
    if days is not None:
        metrics = {"response": {"ssl_certificate": {"days_until_expiration": days}}}
        await _set(scene, at, metrics=json.dumps(metrics))
    await deliver_in(scene.db)


@pytest.mark.parametrize("minute_job_first", [False, True])
async def test_heartbeat_judged_by_the_minute_job_before_the_release(
    db: AsyncSession, wire: Wire, minute_job_first: bool
) -> None:
    """Told before; ended inside; a new outage goes on at the end; reminders on.
    Expected: down, up, down. The minute job runs in the ~25 s before the release."""
    check_id, _ = await make_heartbeat(db, period_seconds=300, grace_seconds=60)
    await watch_all(db, resend_interval_minutes=5)
    await stored_result(db, check_id, timedelta(minutes=90), error="failed")
    await set_calls(db, check_id, due=timedelta(minutes=60), called=None)
    await deliver_in(db)
    assert wire.told() == ["down"]
    window = await open_window(db, checks=[check_id])
    await stored_result(db, check_id, timedelta(minutes=30))
    await decide_in(db)
    await stored_result(db, check_id, timedelta(minutes=20), error="failed")
    await decide_in(db)
    await db.execute(
        update(NotificationLog)
        .values(
            sent_at=NotificationLog.sent_at - timedelta(minutes=90),
            delivered_at=NotificationLog.delivered_at - timedelta(minutes=90),
        )
        .execution_options(synchronize_session=False)
    )
    db.expire_all()
    window = await db.merge(window)
    assert wire.told() == ["down"]
    await close_window(db, window, ago=0.1)
    if minute_job_first:
        await minute_pass(db)
        await deliver_in(db)
    await release_in(db)
    assert wire.told() == ["down", "up", "down"]


@pytest.mark.parametrize("put_off", [False, True])
async def test_a_put_off_row_takes_the_room_of_another_checks_outage(
    db: AsyncSession, wire: Wire, put_off: bool
) -> None:
    """Provider takes 1 an hour. Check two's outage was rate limited; its window has
    since passed. A notice of check one waits for the maintenance window."""
    scene = await make_scene(db)
    scene.provider.rate_limit_count = 1
    scene.provider.rate_limit_window_minutes = 60
    other = make_check(agent_id=scene.agents[0].id, assignment_mode="manual")
    third = make_check(agent_id=scene.agents[0].id, assignment_mode="manual")
    db.add_all([other, third])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=scene.alert.id, check_id=c.id)
            for c in (other, third)
        ]
    )
    await db.flush()
    now = utc_now()
    a = scene.agents[0]
    await scene.report(
        a, now - timedelta(minutes=95), False, check=third
    )  # takes the room
    await scene.report(
        a, now - timedelta(minutes=94), False, check=other
    )  # rate limited
    assert wire.told() == ["down"]
    if put_off:
        wire.dead.add(FIRST)
        scene.provider.rate_limit_count = None
        await db.flush()
        await scene.report(a, now - timedelta(minutes=93), False)
        scene.provider.rate_limit_count = 1
        await db.flush()
        wire.dead.clear()
    await open_window(db, checks=[scene.check.id])
    await scene.age_log(90)
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    for ago in (3, 2, 1):
        await scene.report(a, utc_now() - timedelta(minutes=ago), False, check=other)
    assert wire.told() == ["down", "down"]


@pytest.mark.parametrize("how", ["control", "offline_at_end"])
async def test_no_data_recovery_lost_when_the_agent_goes_offline_inside(
    db: AsyncSession, wire: Wire, how: str
) -> None:
    scene = await make_scene(
        db,
        alert={"trigger_type": "no_data", "trigger_config": {"missed_intervals": 3}},
        interval_seconds=60,
    )
    agent = scene.agents[0]
    now = utc_now()
    scene.check.created_at = now - timedelta(days=2)
    agent.last_seen = now
    await db.flush()
    await _run(scene, 200, True)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    assert wire.told() == ["down"]
    await scene.age_log(120)
    window = await open_window(db, checks=[scene.check.id], agents=[agent.id])
    # Reports again inside.
    await _run(scene, 1, True)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    assert wire.told() == ["down"]
    if how == "offline_at_end":
        # An hour later: agent dies; its results are an hour old.
        await db.execute(
            update(CheckResult).values(
                timestamp=CheckResult.timestamp - timedelta(minutes=45)
            )
        )
        await scene.age_log(45)
        agent.last_seen = utc_now() - timedelta(minutes=45)
        await db.flush()
        await SilenceAlertCoreService.evaluate(db)
    await close_window(db, window)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    if how == "offline_at_end":
        # and the agent comes back, the check reporting
        agent.last_seen = utc_now()
        await _run(scene, 0, True)
        await SilenceAlertCoreService.evaluate(db)
        await deliver_in(db)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("ended", [False, True])
@pytest.mark.parametrize("out", ["no", "pause", "disable", "archive"])
async def test_a_put_off_notice_of_an_agent_taken_out(
    db: AsyncSession, wire: Wire, ended: bool, out: str
) -> None:
    scene = await make_scene(db)
    wire.dead.add(FIRST)
    await _run(scene, 65, False)
    wire.dead.clear()
    window = await open_window(db, agents=[scene.agents[0].id])
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    await _run(scene, 30, ended)
    if out == "pause":
        await AgentCoreService.pause_agent(db, scene.agents[0].id)
    elif out == "archive":
        await AgentCoreService.archive_agent(db, scene.agents[0].id)
    elif out == "disable":
        await AgentCoreService.disable_agent(db, scene.agents[0].id)
    await close_window(db, window)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == (["down"] if out == "no" and not ended else [])


@pytest.mark.parametrize("last", ["old", "new"])
async def test_a_certificate_one_of_two_covered_agents_sees(
    db: AsyncSession, wire: Wire, last: str
) -> None:
    """Both agents covered; a sees the old certificate, b the renewed one."""
    scene = await make_scene(db, agents=2, mode="replicate", alert=dict(SSL))
    a, b = scene.agents
    window = await open_window(db, checks=[scene.check.id])
    for ago in (30, 20):
        await _cert(scene, a if last == "new" else b, ago, 5 if last == "new" else 80)
        await _cert(
            scene, b if last == "new" else a, ago - 1, 80 if last == "new" else 5
        )
    await close_window(db, window)
    await release_in(db)
    assert "down" in wire.told()


@pytest.mark.parametrize("at_end", ["ok", "timeout"])
async def test_a_put_off_certificate_warning_renewed_inside(
    db: AsyncSession, wire: Wire, at_end: str
) -> None:
    scene = await make_scene(db, alert=dict(SSL))
    a = scene.agents[0]
    wire.dead.add(FIRST)
    await _cert(scene, a, 65, 5)
    wire.dead.clear()
    window = await open_window(db, checks=[scene.check.id])
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    await _cert(scene, a, 30, 80)
    if at_end == "timeout":
        await _cert(scene, a, 20, None, ok=False)
    await close_window(db, window)
    await release_in(db)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == []


async def test_the_migration_goes_down_and_up_with_rows(
    db: AsyncSession, wire: Wire
) -> None:
    path = (
        Path(__file__).parents[2]
        / "alembic"
        / "versions"
        / "037_maintenance_windows.py"
    )
    spec = importlib.util.spec_from_file_location("m037", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scene = await make_scene(db)
    wire.dead.add(FIRST)
    await _run(scene, 65, False)
    await open_window(db, checks=[scene.check.id], agents=[scene.agents[0].id])
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    assert len(list(await db.scalars(select(MaintenanceHold)))) == 1
    tables = (
        "maintenance_windows",
        "maintenance_holds",
        "maintenance_window_checks",
        "maintenance_window_agents",
    )

    async def shape() -> tuple[Any, Any]:
        cols = (
            await db.execute(
                text(
                    "SELECT table_name, column_name, data_type, is_nullable, character_maximum_length, col_description((table_schema||'.'||table_name)::regclass::oid, ordinal_position)"
                    " FROM information_schema.columns WHERE table_name = ANY(:t) OR (table_name='notification_logs' AND column_name='held_by') ORDER BY 1,2"
                ),
                {"t": list(tables)},
            )
        ).all()
        idx = (
            await db.execute(
                text(
                    "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE tablename = ANY(:t) ORDER BY 1,2"
                ),
                {"t": list(tables)},
            )
        ).all()
        cons = (
            await db.execute(
                text(
                    "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid::regclass::text = ANY(:t) AND contype IN ('f','p') ORDER BY 1,2"
                ),
                {"t": list(tables)},
            )
        ).all()
        return cols, (idx, cons)

    connection = (await db.connection()).sync_connection

    def step(name: str) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            getattr(module, name)()

    before = await shape()
    assert before[0]
    await db.run_sync(lambda _: step("downgrade"))
    assert (await shape())[0] == []
    row = (
        await db.execute(
            text("SELECT status, next_attempt_at IS NOT NULL FROM notification_logs")
        )
    ).one()
    assert tuple(row) == ("retrying", True)
    await db.run_sync(lambda _: step("upgrade"))
    after = await shape()
    assert before[0] == after[0]
    gone = set(map(str, before[1][0] + before[1][1])) ^ set(
        map(str, after[1][0] + after[1][1])
    )
    # env.py's naming convention, which this harness does not load, names the keys.
    assert {each for each in gone if "pk" not in each} == set()


@pytest.mark.parametrize("sibling_reports", [False, True])
async def test_a_siblings_result_tells_a_covered_agents_breach_before_its_end_is_in(
    db: AsyncSession, wire: Wire, sibling_reports: bool
) -> None:
    """a (covered, reports each 60 s) was slow and got well inside; its good result
    is still in it. b, never covered, reports a good result 20 s after the end."""
    scene = await make_scene(
        db,
        agents=2,
        mode="replicate",
        alert={
            "trigger_type": "threshold",
            "trigger_config": {"metric": "latency_ms", "operator": ">", "value": 100},
        },
    )
    a, b = scene.agents
    a.report_interval = 60
    await _run(scene, 95, True, b, 5)
    window = await open_window(db, agents=[a.id])
    await _run(scene, 1.5, True, a, 500)
    assert wire.told() == []
    good_at = utc_now() - timedelta(seconds=30)
    await close_window(db, window, ago=20 / 60)
    if sibling_reports:
        await _run(scene, 0, True, b, 5)
    await scene.store(a, good_at, True)
    await release_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("in_time", [True, False])
async def test_no_data_at_the_end_before_the_last_results_are_in(
    db: AsyncSession, wire: Wire, in_time: bool
) -> None:
    """The host was back 30 s before the end and ran its check; the agent reports each
    60 s. The silence pass runs 10 s after the end."""
    scene = await make_scene(
        db,
        alert={"trigger_type": "no_data", "trigger_config": {"missed_intervals": 3}},
        interval_seconds=60,
    )
    agent = scene.agents[0]
    agent.report_interval = 60
    agent.last_seen = utc_now()
    scene.check.created_at = utc_now() - timedelta(days=2)
    await db.flush()
    await _run(scene, 30, True)
    window = await open_window(db, checks=[scene.check.id], agents=[agent.id])
    await SilenceAlertCoreService.evaluate(db)
    assert await holds(db, still=True) == ["patch night"]
    ran_at = utc_now() - timedelta(seconds=35)
    await close_window(db, window, ago=10 / 60)
    if in_time:
        await scene.store(agent, ran_at, True)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    if not in_time:
        await scene.store(agent, ran_at, True)
    await SilenceAlertCoreService.evaluate(db)
    await deliver_in(db)
    assert wire.told() == []


@pytest.mark.parametrize("change", ["name", "start"])
async def test_a_weekly_window_ended_tonight_and_then_moved_later(
    db: AsyncSession, change: str
) -> None:
    """Ended an hour in; then the start for the weeks to come is set later."""

    scene = await make_scene(db)
    now = utc_now()
    start = now - timedelta(hours=1)
    window = await open_window(
        db,
        checks=[scene.check.id],
        kind=MaintenanceWindowKind.WEEKLY,
        starts_at=None,
        ends_at=None,
        days=[start.strftime("%A").lower()],
        start_time=start.strftime("%H:%M"),
        duration_minutes=240,
    )
    await MaintenanceWindowCoreService.end_window(db, window.id, "ed")
    later = now + timedelta(minutes=10)
    changes = (
        {"name": "n"} if change == "name" else {"start_time": later.strftime("%H:%M")}
    )
    await MaintenanceWindowCoreService.update_window(
        db, window.id, MaintenanceWindowUpdate.model_validate(changes), "ed"
    )
    assert schedule_of(window).open_at(now + timedelta(minutes=20)) is None


@pytest.mark.parametrize("sibling_reports", [False, True])
async def test_a_siblings_good_result_tells_the_covered_agents_last_failure(
    db: AsyncSession, wire: Wire, sibling_reports: bool
) -> None:
    """a: down told before; up, down, up inside, the last still in the agent (60 s)."""
    scene = await make_scene(db, agents=2, mode="replicate")
    a, b = scene.agents
    a.report_interval = 60
    await _run(scene, 95, True, b)
    await _run(scene, 90, False, a)
    window = await open_window(db, agents=[a.id])
    await _run(scene, 30, True, a)
    await _run(scene, 1.5, False, a)
    good_at = utc_now() - timedelta(seconds=30)
    await close_window(db, window, ago=20 / 60)
    if sibling_reports:
        await _run(scene, 0, True, b)
    await scene.store(a, good_at, True)
    await release_in(db)
    assert wire.told() == ["down", "up"]


@pytest.mark.parametrize("heartbeat", [60, 600])
async def test_an_agent_that_reports_but_beats_rarely(
    db: AsyncSession, wire: Wire, heartbeat: int
) -> None:
    """The window closed 90 s ago. The agent reports results every 10 s; its last
    heartbeat was 30 s, or 200 s, ago (within its interval)."""
    scene = await make_scene(db)
    agent = scene.agents[0]
    agent.heartbeat_interval = heartbeat
    window = await open_window(db, checks=[scene.check.id])
    await _run(scene, 30, False)
    await close_window(db, window, ago=1.5)
    await look_in(db)
    hold = (await db.scalars(select(MaintenanceHold))).one()
    hold.uncovered_at = utc_now() - timedelta(seconds=88)
    agent.last_seen = utc_now() - timedelta(seconds=30 if heartbeat == 60 else 200)
    await db.flush()
    other = make_check(agent_id=agent.id)
    db.add(other)
    await db.flush()
    await scene.store(agent, utc_now(), True, check=other)
    await look_in(db)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("ran", [True, False])
@pytest.mark.parametrize("how", ["moved", "enabled"])
async def test_a_stale_failure_is_told_at_the_end(
    db: AsyncSession, wire: Wire, how: str, ran: bool
) -> None:
    """The host is replaced inside the window: its check failed, is moved to the new
    host's agent (or was off during the work and is on again), and the editor ends the
    window. The agent takes the check at its next heartbeat, up to 60 s away; the
    worker judges 36 s after the end."""
    scene = await make_scene(db, interval_seconds=60)
    agent = scene.agents[0]
    if how == "moved":
        agent = make_agent()
        db.add(agent)
        await db.flush()
    window = await open_window(db, checks=[scene.check.id])
    await scene.report(scene.agents[0], utc_now() - timedelta(minutes=50), False)
    if how == "moved":
        done = await CheckCoreService.bulk_modify(
            db, [scene.check.id], CheckUpdate(), agent.id, actor_is_admin=True
        )
        assert done["success_count"] == 1, done
    else:
        for on in (False, True):
            await CheckCoreService.bulk_set_enabled(
                db, [scene.check.id], enabled=on, actor_is_admin=True
            )
    await db.refresh(scene.check)
    assert (scene.check.agent_id, scene.check.enabled) == (agent.id, True)
    if ran:
        await scene.report(agent, utc_now(), True)
    await MaintenanceWindowCoreService.end_window(db, window.id, "ed")
    await look_in(db)
    await wait_out(db, waited=0.6)
    await look_in(db)
    at_the_end = list(wire.told())
    await scene.report(agent, utc_now(), True)
    assert (at_the_end, wire.told()) == ([], [])


@pytest.mark.parametrize("ran", [True, False])
async def test_a_distributed_check_taken_over_just_before_the_close(
    db: AsyncSession, wire: Wire, ran: bool
) -> None:
    """The covered agent's last run failed and it went down 3 minutes ago; its
    stand-in, which no window covers, has not run the check yet (interval 5 min)."""
    scene = await make_scene(db, agents=2, mode="distribute", interval_seconds=300)
    owner, other = scene.owner_and_other()
    window = await open_window(db, checks=[scene.check.id])
    await scene.report(owner, utc_now() - timedelta(minutes=4), False)
    owner.status = "offline"
    owner.last_seen = utc_now() - timedelta(minutes=4)
    other.last_seen = utc_now()
    await db.flush()
    if ran:
        await scene.report(other, utc_now(), True)
    await MaintenanceWindowCoreService.end_window(db, window.id, "ed")
    await look_in(db)
    await wait_out(db, waited=0.6)
    owner.last_seen = utc_now() - timedelta(minutes=4)
    await db.flush()
    await look_in(db)
    first = list(wire.told())
    await scene.report(other, utc_now(), True)
    assert (first, wire.told()) == ([], [])


async def test_a_notice_put_off_for_a_check_changed_inside_is_not_sent(
    db: AsyncSession, wire: Wire
) -> None:
    """Its target was changed during the work: what it failed at says nothing of it now,
    and its next result does."""
    scene = await make_scene(db)
    wire.dead.add(FIRST)
    await _run(scene, 65, False)
    wire.dead.clear()
    window = await open_window(db, checks=[scene.check.id])
    await deliver_in(db, now=utc_now() + timedelta(minutes=1))
    scene.check.updated_at = utc_now()
    await close_window(db, window)
    await release_in(db, waited=1)
    assert await holds(db, still=True) == ["patch night"]
    await release_in(db, waited=6)
    await deliver_in(db, now=utc_now() + timedelta(minutes=10))
    assert wire.told() == []
    await _run(scene, 0, False)
    assert wire.told() == ["down"]


@pytest.mark.parametrize("weekly", [0, 10])
async def test_one_old_stamp_holds_up_the_server(
    db: AsyncSession, wire: Wire, weekly: int
) -> None:
    scene = await make_scene(db, agents=2, mode="replicate")
    day = (utc_now() + timedelta(days=3)).strftime("%A").lower()
    for _ in range(weekly):
        await open_window(
            db,
            kind=MaintenanceWindowKind.WEEKLY,
            starts_at=None,
            ends_at=None,
            days=[day],
            start_time="03:00",
            duration_minutes=60,
            tags=["elsewhere"],
        )
    took = []
    for n in range(2):
        await scene.store(
            scene.agents[0], datetime(2, 1, 1, tzinfo=UTC) + timedelta(seconds=n), True
        )
        started = time.perf_counter()
        await deliver_in(db)
        took.append(round(time.perf_counter() - started, 2))
    assert max(took) < 1.5


async def test_an_agents_hold_after_its_alert_changed_trigger(
    db: AsyncSession, wire: Wire
) -> None:
    scene = await make_scene(
        db, alert={"trigger_type": "agent_offline", "trigger_config": {}}
    )
    agent = scene.agents[0]
    agent.last_seen = utc_now() - timedelta(minutes=30)
    await db.flush()
    window = await open_window(db, agents=[agent.id])
    await SilenceAlertCoreService.evaluate(db)
    assert await holds(db, still=True) == ["patch night"]
    await AlertCoreService.update_alert(
        db,
        scene.alert.id,
        AlertUpdate.model_validate(
            {
                "trigger_type": "status_change",
                "trigger_config": {"on_status": ["error"]},
            }
        ),
    )
    await close_window(db, window)
    agent.last_seen = utc_now()
    await db.flush()
    await SilenceAlertCoreService.evaluate(db)
    await release_in(db)
    await SilenceAlertCoreService.evaluate(db)
    await release_in(db, waited=60)
    assert await holds(db, still=True) == []


@pytest.mark.parametrize("purged", [False, True])
async def test_no_window_a_renewal_after_the_purge(
    db: AsyncSession, wire: Wire, purged: bool
) -> None:
    """No window. A certificate warned of 40 days ago, the alert off and on again a day
    later, the log purged at 30 days, the certificate renewed."""
    scene = await make_scene(
        db,
        alert={
            "trigger_type": "ssl_cert_expiry",
            "trigger_config": {"days_thresholds": [60]},
        },
    )
    agent = scene.agents[0]
    await _cert(scene, agent, 30, 50)
    assert wire.told() == ["down"]
    await scene.age_log(24 * 60)
    for on in (False, True):
        await AlertCoreService.update_alert(
            db, scene.alert.id, AlertUpdate(is_enabled=on)
        )
    await scene.age_log(39 * 24 * 60 - 60 * 12)
    if purged:
        gone = await NotificationLogCRUD.delete_older_than(
            db, utc_now() - timedelta(days=39)
        )
        assert gone == 1
        db.expire_all()
        await db.refresh(scene.alert)
        await db.refresh(scene.check)
        await db.refresh(agent)
    await _cert(scene, agent, 0, 365)
    assert wire.told() == ["down", "up"]
