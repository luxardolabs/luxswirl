"""A heartbeat under a check of its job's host: which missed calls are held, which are
told, and what says why."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from app.core import rate_limit, server_start
from app.core.datetime_utils import utc_now
from app.core.heartbeat_call import HeartbeatCall
from app.core.missed_call import missed_call_due, missed_call_metrics
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import HeartbeatCallKind
from app.models.heartbeat_model import Heartbeat
from app.models.notification_log_model import NotificationLog
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.heartbeats import (
    job_call,
    make_heartbeat,
    minute_pass,
    set_calls,
    watch_all,
)
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

NIGHTLY = {
    "period_seconds": None,
    "schedule": {"type": "cron", "lines": ["0 2 * * *"], "time_zone": "UTC"},
}
# Minutes before the call is found missing, and whether the host's ping passed then. The
# call was due 61 minutes before: its grace is an hour, and the pass comes a minute late.
UP = ((120, True), (62, True), (30, True), (1, True))
DOWN_NOW = ((120, True), (30, False), (1, False))
DOWN_AS_IT_WAS_DUE = ((90, True), (62, False), (50, False), (40, True), (1, True))
DOWN_FOR_A_MINUTE_OF_IT = ((62, True), (30, False), (29, True), (1, True))
DOWN_BEFORE_IT_WAS_DUE = ((90, False), (80, True), (62, True), (1, True))


@pytest.fixture(autouse=True)
def fresh_limits() -> Iterator[None]:
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _ping(db: AsyncSession, name: str = "host", **over: Any) -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name=name, **over)
    db.add(check)
    await db.flush()
    return check


async def _ran(
    db: AsyncSession,
    check: Check,
    runs: Sequence[tuple[float, bool]],
    before: datetime | None = None,
) -> None:
    """The check's results, in place of any it had: each minutes before `before`."""
    await db.execute(delete(CheckResult).where(CheckResult.check_id == check.id))
    before = before or utc_now()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=check.agent_id,
            success=passed,
            timestamp=before - timedelta(minutes=ago),
        )
        for ago, passed in runs
    )
    await db.flush()


async def _miss(db: AsyncSession, check_id: UUID) -> None:
    """The deadline passed a minute ago; the minute job, then both alert workers."""
    await set_calls(
        db, check_id, due=-timedelta(minutes=1), called=-timedelta(hours=25)
    )
    assert await minute_pass(db) == [check_id]
    await _alerts(db)


async def _alerts(db: AsyncSession) -> None:
    await decide_in(db)
    await deliver_in(db)


async def _reasons(db: AsyncSession, check_id: UUID) -> list[str | None]:
    rows = await db.scalars(
        select(NotificationLog.error_message).where(
            NotificationLog.check_id == check_id,
            NotificationLog.notification_hash == "parent_down",
        )
    )
    return list(rows)


@pytest.mark.parametrize(
    ("host", "told"),
    [
        (UP, ["down"]),
        (DOWN_NOW, []),
        (DOWN_AS_IT_WAS_DUE, []),
        (DOWN_FOR_A_MINUTE_OF_IT, []),
        (DOWN_BEFORE_IT_WAS_DUE, ["down"]),
    ],
)
@pytest.mark.parametrize("when", [{}, NIGHTLY], ids=["period", "schedule"])
async def test_a_missed_call_is_held_when_the_host_was_down_while_it_was_due(
    db: AsyncSession,
    wire: Wire,
    host: Sequence[tuple[float, bool]],
    told: list[str],
    when: dict[str, Any],
) -> None:
    await watch_all(db)
    parent = await _ping(db)
    check_id, _ = await make_heartbeat(db, **when, depends_on_check_id=parent.id)
    await _ran(db, parent, host)

    await _miss(db, check_id)

    assert wire.told() == told
    assert await _reasons(db, check_id) == (
        []
        if told
        else ["Suppressed: parent check 'host' was down when the call was due"]
    )


async def test_a_run_that_began_and_hangs_is_told_while_the_host_is_down(
    db: AsyncSession, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host let the job begin, so what it has to say is no missed call's."""
    monkeypatch.setattr(server_start, "STARTED_AT", utc_now() - timedelta(days=2))
    await watch_all(db)
    parent = await _ping(db)
    check_id, token = await make_heartbeat(db, depends_on_check_id=parent.id)
    await set_calls(db, check_id, due=timedelta(), called=-timedelta(hours=25))
    begun = HeartbeatCall(kind=HeartbeatCallKind.START)
    assert await HeartbeatCoreService.record_call(db, token, begun)
    await _ran(db, parent, DOWN_NOW)

    assert await minute_pass(db, utc_now() + timedelta(minutes=1)) == [check_id]
    await _alerts(db)

    assert wire.told() == ["down"]
    ((_, sent),) = wire.got
    assert sent.error_message.endswith("and has not finished")
    assert await _reasons(db, check_id) == []


async def test_the_check_above_the_parent_holds_it_too(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    switch = await _ping(db, "switch")
    host = await _ping(db, depends_on_check_id=switch.id)
    check_id, _ = await make_heartbeat(db, depends_on_check_id=host.id)
    await _ran(db, switch, DOWN_AS_IT_WAS_DUE)
    await _ran(db, host, UP)

    await _miss(db, check_id)

    assert wire.told() == []
    assert await _reasons(db, check_id) == [
        "Suppressed: 'switch', which it depends on through 'host', was down when the "
        "call was due"
    ]


async def test_a_host_no_longer_watched_holds_nothing(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    parent = await _ping(db, enabled=False)
    check_id, _ = await make_heartbeat(db, depends_on_check_id=parent.id)
    await _ran(db, parent, DOWN_NOW)

    await _miss(db, check_id)

    assert wire.told() == ["down"]


async def test_what_the_job_says_itself_is_told_while_the_host_is_down(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    parent = await _ping(db)
    _, token = await make_heartbeat(db, depends_on_check_id=parent.id)
    await _ran(db, parent, DOWN_NOW)

    await HeartbeatCoreService.record_call(db, token, job_call(failed=True))
    await _alerts(db)

    assert wire.told() == ["down"]


async def test_the_next_missed_call_is_told_with_the_host_back(
    db: AsyncSession, wire: Wire
) -> None:
    """Judged again each minute meanwhile, the held one stays held."""
    await watch_all(db)
    parent = await _ping(db)
    check_id, token = await make_heartbeat(db, depends_on_check_id=parent.id)
    await _ran(db, parent, DOWN_AS_IT_WAS_DUE)
    await _miss(db, check_id)
    assert await minute_pass(db) == []
    await _alerts(db)
    assert wire.told() == []

    await _ran(db, parent, UP)
    await _miss(db, check_id)
    assert wire.told() == ["down"]

    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await _alerts(db)
    assert wire.told() == ["down", "up"]


async def test_a_good_call_after_a_held_one_tells_of_no_recovery(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    parent = await _ping(db)
    check_id, token = await make_heartbeat(db, depends_on_check_id=parent.id)
    await _ran(db, parent, DOWN_AS_IT_WAS_DUE)
    await _miss(db, check_id)

    await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await _alerts(db)

    assert wire.told() == []


@pytest.mark.parametrize(("nights", "told"), [(3, []), (4, ["down"])])
async def test_a_host_down_night_after_night_hides_the_job_for_three_of_them(
    db: AsyncSession, wire: Wire, nights: int, told: list[str]
) -> None:
    await watch_all(db)
    parent = await _ping(db)
    check_id, _ = await make_heartbeat(db, depends_on_check_id=parent.id)
    check = await db.get(Check, check_id)
    assert check is not None
    now = utc_now()
    day = 24 * 60
    await _ran(
        db,
        parent,
        [
            (night * day + ago, passed)
            for night in range(nights)
            for ago, passed in DOWN_AS_IT_WAS_DUE
        ],
        now,
    )
    for night in reversed(range(nights)):
        at = now - timedelta(days=night)
        await HeartbeatCoreService._store(
            db,
            check,
            at,
            error="No call",
            metrics=missed_call_metrics(at - timedelta(minutes=61)),
        )
        await _alerts(db)

    assert wire.told() == told


async def test_a_monthly_job_stays_held_once_its_results_are_dropped(
    db: AsyncSession, wire: Wire
) -> None:
    """Results are kept a week at the least, and its next call is due in a month."""
    await watch_all(db)
    parent = await _ping(db)
    check_id, _ = await make_heartbeat(
        db, depends_on_check_id=parent.id, period_seconds=30 * 86_400
    )
    await _ran(db, parent, DOWN_AS_IT_WAS_DUE)
    await _miss(db, check_id)
    await db.execute(
        delete(CheckResult).where(CheckResult.check_id.in_([check_id, parent.id]))
    )
    then = utc_now() - timedelta(days=8)
    await db.execute(
        update(Heartbeat)
        .where(Heartbeat.check_id == check_id)
        .values(last_result_at=then)
    )
    await db.execute(
        update(NotificationLog).values(sent_at=then, check_result_timestamp=then)
    )
    db.expire_all()

    assert await minute_pass(db) == []
    await _alerts(db)

    assert wire.told() == []


async def test_the_insights_name_the_check_that_held_it(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    parent = await _ping(db)
    check_id, _ = await make_heartbeat(db, depends_on_check_id=parent.id)
    await _ran(db, parent, DOWN_AS_IT_WAS_DUE)
    await _miss(db, check_id)

    _, token = await user_with_token(db, "viewer", ["*"])
    async with mcp_http() as http:
        caller = McpCaller(http, token)
        why = await caller.ok("explain_alerts", check_id=str(check_id))
        _, happened = await caller.call("what_happened", hours=24)

    assert why["would_tell"] is False
    held = " ".join(why["alerts"][0]["held_by"])
    assert "depends on, host, was down when the call was due" in held
    assert "parent check 'host' was down when the call was due" in happened


@pytest.mark.parametrize(
    "metrics",
    [
        {},
        {"heartbeat": None},
        {"heartbeat": {"due_at": 5}},
        {"heartbeat": {"due_at": "soon"}},
        {"heartbeat": {"due_at": "2026-12-30T02:00:00"}},
    ],
)
def test_metrics_that_name_no_moment_are_no_missed_call(
    metrics: dict[str, Any],
) -> None:
    assert missed_call_due(metrics) is None
