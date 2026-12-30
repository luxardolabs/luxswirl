"""The runs of a heartbeat's job: timed from its start to its end, down when one hangs,
judged by how long the others took, and never blamed for what the server missed."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core import rate_limit, server_start
from app.core.datetime_utils import utc_now
from app.core.heartbeat_call import HeartbeatCall
from app.core.heartbeat_words import FAILED_RUN, broken_rule
from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.check_result_model import CheckResult
from app.models.enum_model import (
    HeartbeatCallKind,
    HeartbeatRunState,
    UnusualRun,
)
from app.models.heartbeat_model import Heartbeat
from app.models.heartbeat_run_model import HeartbeatRun
from app.schemas.check_schema import CheckUpdate
from app.schemas.heartbeat_schema import HeartbeatUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.heartbeat_activity_core_service import unlike
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from fixtures.alert_scene import Wire, open_wire
from fixtures.heartbeats import DAY, HOUR, make_heartbeat, set_calls, watch_all
from fixtures.outbox import decide_in, deliver_in
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

START, SUCCESS, FAIL = (
    HeartbeatCallKind.START,
    HeartbeatCallKind.SUCCESS,
    HeartbeatCallKind.FAIL,
)


@pytest.fixture(autouse=True)
def long_up(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A server that started long ago, and no limit spent."""
    monkeypatch.setattr(server_start, "STARTED_AT", utc_now() - timedelta(days=60))
    rate_limit.reset_ping_limits()
    yield
    rate_limit.reset_ping_limits()


@pytest.fixture
def wire() -> Iterator[Wire]:
    yield from open_wire()


async def _call(
    db: AsyncSession, token: str, kind: HeartbeatCallKind, **over: Any
) -> None:
    call = HeartbeatCall(kind=kind, **over)
    assert await HeartbeatCoreService.record_call(db, token, call)


async def _begun(db: AsyncSession, check_id: UUID, ago: timedelta) -> None:
    """The run going on began `ago`, held to its limit from then."""
    run = (await HeartbeatActivityCRUD.newest_going_on(db, [check_id]))[check_id]
    if run.ends_by is not None:
        run.ends_by -= ago
    run.started_at -= ago
    await db.flush()


async def _pass(db: AsyncSession) -> tuple[int, int]:
    """The minute job on this session: the runs past their limit, the missed calls."""
    now = utc_now()
    since = server_start.STARTED_AT
    overran = [
        await HeartbeatCoreService.record_overrun(db, run_id, check_id, now)
        for run_id, check_id in await HeartbeatActivityCRUD.overrun(
            db, now, started_at=since
        )
    ]
    missed = [
        await HeartbeatCoreService.record_missed(db, check_id, now)
        for check_id in await HeartbeatCoreService.overdue(db, now, started_at=since)
    ]
    return sum(overran), sum(missed)


async def _results(db: AsyncSession, check_id: UUID) -> list[tuple[bool, str | None]]:
    rows = await db.execute(
        select(CheckResult.success, CheckResult.error)
        .where(CheckResult.check_id == check_id)
        .order_by(CheckResult.timestamp)
    )
    return [(success, error) for success, error in rows]


async def _runs(db: AsyncSession, check_id: UUID) -> list[HeartbeatRun]:
    return (await HeartbeatActivityCRUD.list_runs(db, check_id, skip=0, limit=50))[0]


async def _beat(db: AsyncSession, check_id: UUID) -> Heartbeat:
    beat = (await HeartbeatCRUD.get_many(db, [check_id]))[check_id]
    return beat


async def _good_runs(db: AsyncSession, check_id: UUID, *seconds: float) -> None:
    """Good runs of those times, one a day."""
    for days, took in enumerate(seconds, start=1):
        began = utc_now() - timedelta(days=days)
        db.add(
            HeartbeatRun(
                check_id=check_id,
                started_at=began,
                ended_at=began + timedelta(seconds=took),
                state=HeartbeatRunState.SUCCEEDED,
            )
        )
    await db.flush()


async def test_a_start_says_nothing_of_up_or_down(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    before = await _beat(db, check_id)
    due, called = before.due_at, before.last_call_at

    await _call(db, token, START)
    await _call(db, token, HeartbeatCallKind.LOG, text="halfway")

    after = await _beat(db, check_id)
    assert (after.due_at, after.last_call_at, after.last_success) == (due, called, None)
    assert await _results(db, check_id) == []


async def test_a_run_is_timed_from_its_start_to_its_end(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(minutes=14))
    await _call(db, token, SUCCESS)

    (run,) = await _runs(db, check_id)
    assert run.state is HeartbeatRunState.SUCCEEDED
    assert run.run_seconds == pytest.approx(840, abs=5)
    result = await db.scalar(select(CheckResult))
    assert result is not None
    # Its run time, and no response time for a latency alert to read.
    assert result.latency_ms is None
    assert result.get_metrics()["heartbeat"]["run_seconds"] == pytest.approx(840, abs=5)


async def test_a_failure_says_how_long_it_ran(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    await _call(db, token, FAIL)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(minutes=14))
    await _call(db, token, FAIL)
    await _call(db, token, HeartbeatCallKind.EXIT, exit_status=3)
    await _call(db, token, HeartbeatCallKind.EXIT, exit_status=0)

    assert await _results(db, check_id) == [
        (False, FAILED_RUN),
        (False, "The job failed after 14 min"),
        (False, "The job failed, with exit status 3"),
        (True, None),
    ]


async def test_runs_that_overlap_are_told_apart_by_their_ids(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    one, two = uuid4(), uuid4()
    await _call(db, token, START, run_id=one)
    await _begun(db, check_id, timedelta(hours=1))
    # Sent again: the run began when it was first said.
    await _call(db, token, START, run_id=one)
    await _call(db, token, START, run_id=two)
    await _call(db, token, FAIL, run_id=two)
    # An end with no id is neither's.
    await _call(db, token, SUCCESS)
    await _call(db, token, SUCCESS, run_id=one)

    runs = {run.run_id: run for run in await _runs(db, check_id)}
    assert len(runs) == 2
    assert runs[two].state is HeartbeatRunState.FAILED
    assert runs[one].state is HeartbeatRunState.SUCCEEDED
    assert runs[one].run_seconds == pytest.approx(3600, abs=5)


async def test_without_an_id_the_last_start_counts(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(days=1))
    await _call(db, token, START)
    await _call(db, token, SUCCESS)

    ended, lost = await _runs(db, check_id)
    assert (ended.state, lost.state) == (
        HeartbeatRunState.SUCCEEDED,
        HeartbeatRunState.LOST,
    )
    assert (ended.run_seconds or 0) < 60


async def test_a_run_past_its_limit_is_told_once_and_its_end_ends_it(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db, notify_on_recovery=True)
    check_id, token = await make_heartbeat(db, max_run_seconds=HOUR)
    await _call(db, token, SUCCESS)
    await _call(db, token, START)
    assert await _pass(db) == (0, 0)
    await _begun(db, check_id, timedelta(minutes=61))

    assert await _pass(db) == (1, 0)
    assert await _pass(db) == (0, 0)
    await decide_in(db)
    await deliver_in(db)
    assert wire.told() == ["down"]
    told = wire.got[0][1].error_message or ""
    assert told.startswith("The job started at ")
    assert told.endswith(" and has not finished, over its limit of 1 h")

    await _call(db, token, SUCCESS)
    await decide_in(db)
    await deliver_in(db)
    assert wire.told() == ["down", "up"]


async def test_one_that_ended_or_was_disabled_meanwhile_is_not_told(
    db: AsyncSession,
) -> None:
    check_id, token = await make_heartbeat(db, max_run_seconds=HOUR)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(hours=2))
    now = utc_now()
    ((run_id, _),) = await HeartbeatActivityCRUD.overrun(
        db, now, started_at=server_start.STARTED_AT
    )

    await CheckCoreService.update_check(
        db, check_id, CheckUpdate(enabled=False), guarded=False
    )
    assert await _pass(db) == (0, 0)
    # Enabled again, it is not held to a run of the time it was off.
    await CheckCoreService.update_check(
        db, check_id, CheckUpdate(enabled=True), guarded=False
    )
    assert await _pass(db) == (0, 0)
    assert not await HeartbeatCoreService.record_overrun(db, run_id, check_id, now)
    assert await _results(db, check_id) == []


async def test_a_limit_past_the_grace_has_the_call_waited_for(
    db: AsyncSession,
) -> None:
    check_id, token = await make_heartbeat(
        db, grace_seconds=HOUR, max_run_seconds=6 * HOUR
    )
    await _call(db, token, SUCCESS)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(hours=3))
    await set_calls(db, check_id, due=-timedelta(hours=1), called=-timedelta(hours=26))

    assert await _pass(db) == (0, 0)
    assert not await HeartbeatCoreService.record_missed(db, check_id, utc_now())

    # Past both, it is one run that hangs, and no missed call besides.
    await _begun(db, check_id, timedelta(hours=4))
    assert await _pass(db) == (1, 0)
    assert await _pass(db) == (0, 0)


async def test_a_start_after_the_deadline_holds_nothing_back(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db, max_run_seconds=6 * HOUR)
    await _call(db, token, SUCCESS)
    await set_calls(db, check_id, due=-timedelta(hours=1), called=-timedelta(hours=26))
    await _call(db, token, START)

    assert await _pass(db) == (0, 1)


async def test_a_missed_call_says_whether_the_job_ever_started(
    db: AsyncSession,
) -> None:
    check_id, token = await make_heartbeat(db)
    await _call(db, token, START)
    await _call(db, token, SUCCESS)
    late = {"due": -timedelta(minutes=1), "called": -timedelta(hours=26)}
    await db.execute(
        update(HeartbeatRun).values(started_at=utc_now() - timedelta(hours=27))
    )
    await set_calls(db, check_id, **late)
    assert await _pass(db) == (0, 1)

    await _call(db, token, START)
    await set_calls(db, check_id, **late)
    assert await _pass(db) == (0, 1)

    _, never, hangs = [error or "" for _, error in await _results(db, check_id)]
    assert never == "The job never started: no call for 26 h, expected every 24 h"
    assert hangs.startswith("The job started at ")
    assert hangs.endswith(" and has not finished")


async def test_what_a_server_that_was_down_missed_blames_no_job(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_id, token = await make_heartbeat(
        db, max_run_seconds=HOUR, tell_unusual_runs=True
    )
    await _good_runs(db, check_id, 600, 600, 600, 600, 600)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(hours=2))
    monkeypatch.setattr(server_start, "STARTED_AT", utc_now() - timedelta(minutes=1))

    # Its end may have been called while the server was down.
    assert await _pass(db) == (0, 0)
    # And this may be the end of a run whose start was.
    await _call(db, token, SUCCESS)
    assert await _results(db, check_id) == [(True, None)]


@pytest.mark.parametrize(
    ("seconds", "usual", "how"),
    [
        (3, 3600, UnusualRun.SHORTER),
        (7300, 3600, UnusualRun.LONGER),
        (1801, 3600, None),
        (7100, 3600, None),
        # Twice as long, and seconds only: the calls themselves come so late.
        (9, 1, None),
    ],
)
def test_unlike_the_others_is_twice_or_half(
    seconds: float, usual: float, how: UnusualRun | None
) -> None:
    assert unlike(seconds, usual) is how


async def test_an_unusual_run_is_marked_and_told_where_asked(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db)
    hour = (3600,) * 4
    await _good_runs(db, check_id, *hour)
    await _call(db, token, START)
    await _call(db, token, SUCCESS)
    # Four runs say nothing of what is usual yet.
    assert (await _runs(db, check_id))[0].unusual is None

    await db.execute(update(HeartbeatRun).values(state=HeartbeatRunState.LOST))
    await _good_runs(db, check_id, *hour, 3600)
    for told in (False, True):
        await HeartbeatCoreService.update(
            db, check_id, HeartbeatUpdate(tell_unusual_runs=told)
        )
        await _call(db, token, START)
        await _call(db, token, SUCCESS)
        run = (await _runs(db, check_id))[0]
        # The job said it ended well, and that is how the run is kept.
        assert (run.unusual, run.state) == (
            UnusualRun.SHORTER,
            HeartbeatRunState.SUCCEEDED,
        )
        await db.execute(
            update(HeartbeatRun)
            .where(HeartbeatRun.id == run.id)
            .values(state=HeartbeatRunState.LOST)
        )

    assert await _results(db, check_id) == [
        (True, None),
        (True, None),
        (False, "The job ended after 0 s, and usually takes 60 min"),
    ]


async def test_a_new_limit_brings_no_run_down_by_itself(db: AsyncSession) -> None:
    check_id, token = await make_heartbeat(db, max_run_seconds=DAY)
    await _call(db, token, START)
    await _begun(db, check_id, timedelta(hours=2))

    await HeartbeatCoreService.update(db, check_id, HeartbeatUpdate(max_run_seconds=60))
    assert await _pass(db) == (0, 0)
    await HeartbeatCoreService.update(
        db, check_id, HeartbeatUpdate(max_run_seconds=None)
    )
    db.expire_all()
    assert (await _runs(db, check_id))[0].ends_by is None


@pytest.mark.parametrize(
    ("text", "whole", "broken"),
    [
        ("backup OK, 0 errors", True, None),
        ("backup ok", True, 'The job\'s text does not have "OK"'),
        (None, True, 'The job\'s text does not have "OK"'),
        ("OK ERROR", True, 'The job\'s text has "ERROR"'),
        # Cut off as it was sent: it may have had it.
        ("backup", False, None),
        ("ERROR", False, 'The job\'s text has "ERROR"'),
    ],
)
def test_a_keyword_rule_is_named(
    text: str | None, whole: bool, broken: str | None
) -> None:
    assert broken_rule(text, ["OK"], ["ERROR"], whole=whole) == broken


async def test_a_good_call_that_breaks_a_rule_is_a_failure_with_its_text(
    db: AsyncSession, wire: Wire
) -> None:
    await watch_all(db)
    check_id, token = await make_heartbeat(
        db, must_contain=["OK"], must_not_contain=["ERROR"]
    )
    await _call(db, token, SUCCESS, text="all OK")
    await _call(db, token, START, text="ERROR is no end")
    await _call(db, token, SUCCESS, text="ERROR: disk full")
    await decide_in(db)
    await deliver_in(db)

    assert [ok for ok, _ in await _results(db, check_id)] == [True, False]
    assert (await _runs(db, check_id))[0].state is HeartbeatRunState.FAILED
    ((_, told),) = wire.got
    assert told.error_message == 'The job\'s text has "ERROR"'
    assert told.job_output == "ERROR: disk full"


async def test_late_is_due_within_the_grace_and_changes_no_health(
    db: AsyncSession,
) -> None:
    check_id, token = await make_heartbeat(db, grace_seconds=HOUR)
    listed = CheckCoreService.list_checks_with_health
    everything = {"with_heartbeats": True}
    # One that never called is unknown, not late.
    await set_calls(db, check_id, due=timedelta(minutes=30), called=None)
    assert (await listed(db, degraded=True, **everything))[1] == 0

    await _call(db, token, SUCCESS)
    assert (await listed(db, degraded=True, **everything))[1] == 0
    await set_calls(db, check_id, due=timedelta(minutes=30), called=None)
    rows, total = await listed(db, degraded=True, **everything)
    assert (total, rows[0][1]) == (1, True)
    assert await _pass(db) == (0, 0)
    assert await _results(db, check_id) == [(True, None)]
