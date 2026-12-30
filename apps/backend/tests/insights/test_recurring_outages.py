"""The checks whose outages repeat on a schedule, over the admin API and MCP."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from app.core.datetime_utils import utc_now
from app.core.display_settings import current_display_settings
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode
from app.services.core import recurring_outage_core_service
from app.services.core.outage_core_service import OutageCoreService
from fixtures.factories import (
    make_agent,
    make_check,
    make_check_result,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from fixtures.outages import MINUTE, admin_api, keep_results_for, outage, outages
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PATH = "checks/recurring-outages"
DAY = timedelta(days=1)


def _past(clock: str, days: int, zone: ZoneInfo | None = None) -> list[datetime]:
    """The last `days` moments a clock of the zone (UTC's) showed that time."""
    hour, minute = map(int, clock.split(":"))
    now = utc_now().astimezone(zone or UTC)
    moments = [
        datetime.combine(
            now.date() - back * DAY, datetime.min.time(), tzinfo=now.tzinfo
        ).replace(hour=hour, minute=minute)
        for back in range(days + 1)
    ]
    return [each for each in moments if now - days * DAY < each < now - 10 * MINUTE]


async def _found(db: AsyncSession, **asked: Any) -> list[dict[str, Any]]:
    async with admin_api(db) as api:
        said = await api.get(PATH, **{"time_zone": "UTC", **asked})
    assert said["count"] == len(said["checks"])
    checks: list[dict[str, Any]] = said["checks"]
    return checks


async def test_a_check_that_fails_every_twelve_hours_is_named(db: AsyncSession) -> None:
    # About six hours from now, both ways: one due just now would be missed.
    hour = (utc_now().hour + 6) % 12
    first, second = f"{hour:02}:11", f"{hour + 12}:11"
    agent, check = await setup_agent_with_check(db)
    starts = [*_past(first, 7), *_past(second, 7)]
    db.add_all(outages(check, agent, starts, minutes=4))
    await db.flush()

    (found,) = await _found(db)

    assert found == {
        "check_id": str(check.id),
        "check_name": check.display_name,
        "check_type": "ping",
        "schedule": f"every 12 h at {first} and {second}",
        "period_minutes": 720,
        "times": [first, second],
        "time_zone": "UTC",
        "outages": len(starts),
        "missed": 0,
        "other_outages": 0,
        "typical_duration_seconds": 240,
        "first_started_at": min(starts).isoformat().replace("+00:00", "Z"),
        "last_started_at": max(starts).isoformat().replace("+00:00", "Z"),
    }


async def test_the_mcp_tool_answers_as_the_route_does(db: AsyncSession) -> None:
    agent, check = await setup_agent_with_check(db)
    db.add_all(outages(check, agent, _past("02:30", 7)))
    await db.flush()
    async with mcp_client(
        (await make_mcp_token(db, "viewer", ["checks:read"]))[1]
    ) as mcp:
        said = await mcp.call("recurring_outages", {"time_zone": "UTC"})
        refused = await mcp.refused("recurring_outages", {"time_zone": "Mars/Base"})
    assert said["checks"] == await _found(db)
    assert said["checks"][0]["schedule"] == "every day at 02:30"
    assert "is not a time zone" in refused


async def test_times_are_by_the_clock_asked_for(db: AsyncSession) -> None:
    tokyo = ZoneInfo("Asia/Tokyo")
    agent, check = await setup_agent_with_check(db)
    db.add_all(outages(check, agent, _past("04:00", 7, tokyo)))
    await db.flush()
    (found,) = await _found(db, time_zone="Asia/Tokyo")
    assert (found["times"], found["time_zone"]) == (["04:00"], "Asia/Tokyo")
    async with admin_api(db) as api:
        # The server's own, when none is asked for.
        shown = current_display_settings().timezone
        assert (await api.get(PATH))["time_zone"] == shown


@pytest.mark.parametrize(
    "params", [{"days": 0}, {"days": 32}, {"time_zone": "../etc"}, {"time_zone": ""}]
)
async def test_a_bad_question_is_refused(
    db: AsyncSession, params: dict[str, Any]
) -> None:
    async with admin_api(db) as api:
        assert (await api.send("GET", PATH, params=params)).status_code == 422


async def test_what_is_no_schedule_is_not_named(db: AsyncSession) -> None:
    now = utc_now()
    agent = make_agent()
    db.add(agent)
    await db.flush()
    flapping, twice, off = (make_check(agent_id=agent.id) for _ in range(3))
    off.enabled = False
    db.add_all([flapping, twice, off])
    await db.flush()
    db.add_all(
        [
            *(
                make_check_result(
                    check_id=flapping.id,
                    agent_id=agent.id,
                    timestamp=now - minute * MINUTE,
                    success=minute % 6 > 1,
                )
                for minute in range(1, 1440)
            ),
            *outages(twice, agent, _past("02:30", 7)[:2]),
            *outages(off, agent, _past("02:30", 7)),
        ]
    )
    await db.flush()
    assert await _found(db) == []


async def test_a_check_two_agents_run_fails_once_a_night(db: AsyncSession) -> None:
    one, two = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    db.add_all([one, two])
    await db.flush()
    check = make_check(
        agent_id=one.id, assignment_mode="replicate", agent_selector={"tags": ["edge"]}
    )
    db.add(check)
    await db.flush()
    nights = _past("02:30", 7)
    late = [night + timedelta(seconds=20) for night in nights]
    db.add_all([*outages(check, one, nights), *outages(check, two, late)])
    await db.flush()
    (found,) = await _found(db)
    assert (found["outages"], found["other_outages"]) == (len(nights), 0)


async def test_a_weekly_schedule_shows_in_a_month(db: AsyncSession) -> None:
    agent, check = await setup_agent_with_check(db)
    last = utc_now().replace(minute=5, second=0, microsecond=0) - DAY
    db.add_all(outages(check, agent, [last - week * 7 * DAY for week in range(5)]))
    await db.flush()
    (found,) = await _found(db, days=31)
    assert (found["period_minutes"], found["outages"]) == (7 * 1440, 5)
    assert found["times"] == [f"{last:%A} {last:%H:%M}"]
    assert await _found(db, days=7) == []


async def test_a_month_read_in_parts_holds_each_outage_once(db: AsyncSession) -> None:
    """Read a few days at a time, an outage that goes on from one part into the next is
    one: outages across an hour's edge, of many whole hours, at a second agent and of a
    second check among them."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    second = make_agent()
    other = make_check(agent_id=agent.id)
    db.add_all([second, other])
    await db.flush()
    hour = now.replace(minute=0, second=0, microsecond=0)
    # Across the edge between the second part read and the third, 3 days ago.
    across = now - 3 * DAY - 3 * 60 * MINUTE
    began = [
        (check, agent, hour - 20 * DAY + 57 * MINUTE, 6),
        (check, agent, hour - 19 * DAY, 200),
        (check, second, hour - 18 * DAY, 3),
        (other, agent, hour - 20 * DAY + 57 * MINUTE, 1),
        (check, agent, across, 240),
        (check, agent, now - 60 * MINUTE, 5),
    ]
    for of_check, at, start, minutes in began:
        db.add_all(outage(of_check, at, start, minutes))
    await db.flush()

    known = await OutageCoreService.begun_since(db, now - 30 * DAY, now)

    def told(of_check: Check) -> list[tuple[datetime, int, datetime | None, bool]]:
        return [
            (span.started_at, span.failures, span.ended_at, span.began_earlier)
            for span in known.by_check[of_check.id]
        ]

    def expected(of_check: Check) -> list[tuple[datetime, int, datetime | None, bool]]:
        return sorted(
            (
                (start, minutes, start + minutes * MINUTE, False)
                for each, _, start, minutes in began
                if each is of_check
            ),
            reverse=True,
        )

    assert told(check) == expected(check)
    assert told(other) == expected(other)
    assert known.known_since == now - 30 * DAY
    alone = await OutageCoreService.begun_since(
        db, now - 30 * DAY, now, check_ids=[other.id]
    )
    assert list(alone.by_check) == [other.id]


async def test_more_outages_than_one_answer_holds(db: AsyncSession) -> None:
    """The newest are read, and since when is said."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db)
    starts = [now - day * DAY for day in range(1, 21)]
    db.add_all(outages(check, agent, starts))
    await db.flush()
    known = await OutageCoreService.begun_since(db, now - 30 * DAY, now, limit=12)
    assert len(known.by_check[check.id]) == 12
    # Of the twelfth, the last failure is the oldest read.
    assert known.known_since == starts[11] + 4 * MINUTE


async def test_a_start_that_is_not_known_is_no_nights(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One agent of a check failed at one time on three nights. On the night before, it
    joined another that had been failing for an hour, which the last failures read say
    nothing of: three starts at one time are no schedule."""
    one, two = make_agent(tags=["edge"]), make_agent(tags=["edge"])
    db.add_all([one, two])
    await db.flush()
    check = make_check(
        agent_id=one.id, assignment_mode="replicate", agent_selector={"tags": ["edge"]}
    )
    other = make_check(agent_id=one.id)
    db.add_all([check, other])
    await db.flush()
    nights = sorted(_past("02:30", 7))[-4:]
    joined = nights[0]
    seconds = timedelta(seconds=20)
    db.add_all(
        [
            *outages(check, one, nights),
            *outage(check, two, joined - 60 * MINUTE + seconds, minutes=60),
            # Fails last a few seconds after that one did.
            *outage(other, one, joined - MINUTE + 2 * seconds, minutes=1),
        ]
    )
    await db.flush()
    assert await _found(db) == []
    # The four of the one agent, and the other check's.
    monkeypatch.setattr(recurring_outage_core_service, "MAX_RUNS", 5)
    assert await _found(db) == []


# ── An outage cut by retention ────────────────────────────────────────────────


async def _four_midnights(
    db: AsyncSession,
    *,
    first_lasts: timedelta = timedelta(0),
    days_before: int = 0,
    mode: AssignmentMode = AssignmentMode.MANUAL,
    new: bool = False,
) -> None:
    """A check that failed for five minutes at each of the last four midnights UTC, the
    first time since `first_lasts` before that, with the results kept from the day of
    that midnight on, or from `days_before` it. It is old, or `new`: made just before it
    first failed, with no result before that one."""
    nights = _past("00:00", 7)[:4]
    first = nights[-1]
    made = first - MINUTE if new else first - 100 * DAY
    agent = make_agent(created_at=first - 100 * DAY)
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        assignment_mode=mode,
        agent_selector=None
        if mode == AssignmentMode.MANUAL
        else {"agent_ids": [agent.agent_name]},
        created_at=made,
    )
    # One whose results go further back.
    other = make_check(agent_id=agent.id)
    db.add_all([check, other])
    await db.flush()
    began = outage(check, agent, first - first_lasts, minutes=5 + first_lasts // MINUTE)
    db.add_all(
        [
            *(began[1:] if new else began),
            *outages(check, agent, nights[:-1]),
            *(
                make_check_result(
                    check_id=other.id, agent_id=agent.id, timestamp=first - n * DAY
                )
                for n in range(60)
            ),
        ]
    )
    await db.flush()
    await keep_results_for(db, (utc_now() - first) // DAY + days_before)


@pytest.mark.parametrize("days", [7, 31])
@pytest.mark.parametrize("mode", [AssignmentMode.MANUAL, AssignmentMode.REPLICATE])
async def test_an_outage_cut_by_retention_is_no_night(
    db: AsyncSession, mode: AssignmentMode, days: int
) -> None:
    """It had gone on for two hours by midnight, and its results from before then are
    dropped: three nights are no schedule."""
    await _four_midnights(db, first_lasts=timedelta(hours=2), mode=mode)
    assert await _found(db, days=days) == []


@pytest.mark.parametrize("mode", [AssignmentMode.MANUAL, AssignmentMode.REPLICATE])
async def test_four_nights_whose_results_are_kept_are_a_schedule(
    db: AsyncSession, mode: AssignmentMode
) -> None:
    await _four_midnights(db, days_before=1, mode=mode)
    (found,) = await _found(db)
    assert (found["schedule"], found["outages"]) == ("every day at 00:00", 4)


@pytest.mark.parametrize("new", [True, False], ids=["made_since", "old"])
async def test_the_first_outage_of_a_check_made_since_is_a_night(
    db: AsyncSession, new: bool
) -> None:
    """The first result kept is a failure. Of an old check, there may have been more."""
    await _four_midnights(db, days_before=2 if new else 0, new=new)
    assert [each["outages"] for each in await _found(db)] == ([4] if new else [])


async def test_a_night_that_could_not_be_judged_in_time_is_not_counted(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer says since when all were."""
    await _four_midnights(db, days_before=1)
    async with admin_api(db) as api:
        whole = datetime.fromisoformat((await api.get(PATH))["since"])

    async def cut(session: AsyncSession, *_: Any) -> Any:
        await session.execute(text("SET LOCAL statement_timeout = 1"))
        await session.execute(text("SELECT pg_sleep(1)"))

    monkeypatch.setattr(OutageHistoryCRUD, "passed_between", cut)
    assert await _found(db) == []
    async with admin_api(db) as api:
        since = datetime.fromisoformat((await api.get(PATH))["since"])
    assert abs(utc_now() - 7 * DAY - whole) < MINUTE
    first_night = since.replace(hour=0, minute=0, second=0, microsecond=0)
    assert timedelta(0) < since - first_night < MINUTE
    assert whole + DAY < since


@pytest.mark.parametrize("days_before", [1, 50], ids=["near", "far"])
async def test_what_came_before_is_asked_only_near_the_oldest_result(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, days_before: int
) -> None:
    """Once, for the first outage of a check with enough for a schedule: a success came
    before each of the others."""
    await _four_midnights(db, days_before=days_before)
    asked = AsyncMock(wraps=OutageHistoryCRUD.passed_between)
    monkeypatch.setattr(OutageHistoryCRUD, "passed_between", asked)
    assert len(await _found(db)) == 1
    assert [len(call.args[1]) for call in asked.await_args_list] == (
        [1] if days_before == 1 else []
    )
