"""What the insight answers make of an outage that began long before their window: whose
notices tell of it, what a viewer reads of its error, and how long the reads take."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

import pytest
from app.core.alert_state import AGENT_OFFLINE
from app.core.datetime_utils import utc_now
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
    setup_agent_with_check,
)
from fixtures.mcp_client import make_mcp_token, mcp_client
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

DAY = timedelta(days=1)
MIN = timedelta(minutes=1)
SECRET = "zq81hhv0"


async def _call(db: AsyncSession, tool: str, **arguments: Any) -> Any:
    token = (await make_mcp_token(db, "viewer", ["*:read"]))[1]
    async with mcp_client(token) as mcp:
        return await mcp.call(tool, arguments)


async def _alert(db: AsyncSession, check: Any, **fields: Any) -> tuple[Any, Any]:
    alert, provider = make_alert(name="Ops", **fields), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=alert.id, check_id=check.id),
            make_alert_notification_mapping(
                alert_id=alert.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    return alert, provider


def _down_notice(
    alert: Any, provider: Any, check: Any, decided_on: Any, **fields: Any
) -> Any:
    return make_notification_log(
        **{
            "alert_id": alert.id,
            "notification_provider_id": provider.id,
            "check_result_id": None,
            "check_result_timestamp": decided_on,
            "check_id": check.id,
            "check_success": False,
            "sent_at": decided_on,
            "notification_hash": "status:down",
            "reached": True,
            **fields,
        }
    )


async def _fill(
    db: AsyncSession, check: Any, agent: Any, start: Any, end: Any, every: int, up: bool
) -> None:
    """A result each `every` seconds from `start` to just before `end`."""
    await db.execute(
        text(
            "INSERT INTO check_results"
            " (id, timestamp, agent_id, check_id, success, latency_ms)"
            " SELECT gen_random_uuid(), t, :agent, :check, :up, 5"
            " FROM generate_series(CAST(:start AS timestamptz),"
            " CAST(:end AS timestamptz) - interval '1 second',"
            " make_interval(secs => :every)) t"
        ),
        {
            "agent": agent.id,
            "check": check.id,
            "up": up,
            "start": start,
            "end": end,
            "every": every,
        },
    )


async def _replicate(db: AsyncSession, interval: int, sites: int) -> tuple[Any, Any]:
    agents = [make_agent(tags=["edge"]) for _ in range(sites)]
    db.add_all(agents)
    await db.flush()
    check = make_check(
        agent_id=agents[0].id,
        interval_seconds=interval,
        assignment_mode="replicate",
        agent_selector={"tags": ["edge"], "match": "all"},
    )
    db.add(check)
    await db.flush()
    return check, agents


# ── What a viewer reads ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("quoted", "target"),
    [
        (f"https://shop.test/k/{SECRET}", "https://shop.test/other"),
        (f"https://shop.test/k/{SECRET}", "https://shop.test/k/"),
        (f"https://shop.test/k/a'b/{SECRET}", "https://shop.test/other"),
    ],
    ids=["control", "target-now-a-prefix", "quote-in-path"],
)
async def test_viewer_reads_no_path_of_a_quoted_url(
    db: AsyncSession, quoted: str, target: str
) -> None:
    agent, check = await setup_agent_with_check(db, check_type="http", target=target)
    db.add(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            success=False,
            error=f"Cannot connect to {quoted}",
        )
    )
    await db.flush()
    (outage,) = (await _call(db, "what_happened", hours=1))["outages"]
    assert SECRET not in outage["error"], outage["error"]
    results = str(await _call(db, "get_check_results", check_id=str(check.id)))
    assert SECRET not in results


# ── An earlier outage's notice ────────────────────────────────────────────────


@pytest.mark.parametrize("was_up", [True, False], ids=["control", "never-up-there"])
async def test_new_site_that_never_succeeded(db: AsyncSession, was_up: bool) -> None:
    """Site one was down 20 days ago for a day, told of, and up since. Site two was
    added 12 days ago and has failed since (the control: after one success)."""
    now = utc_now()
    check, (one, two) = await _replicate(db, 600, 2)
    await _fill(db, check, one, now - 21 * DAY, now - 20 * DAY, 600, True)
    await _fill(db, check, one, now - 20 * DAY, now - 19 * DAY, 600, False)
    await _fill(db, check, one, now - 19 * DAY, now, 600, True)
    added = now - 12 * DAY + 3 * MIN
    if was_up:
        await _fill(db, check, two, added, added + MIN, 600, True)
    await _fill(db, check, two, added + 10 * MIN, now, 600, False)
    alert, provider = await _alert(db, check, is_enabled=False)
    db.add(_down_notice(alert, provider, check, now - 20 * DAY))
    await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=24))["outages"]
    seen = {k: outage[k] for k in ("state", "told", "duration_seconds")}
    assert outage["state"] == "ongoing", seen
    assert not outage["told"], seen
    assert outage["duration_seconds"] < 13 * 86_400, seen


@pytest.mark.parametrize("others", [9, 49], ids=["control", "fifty-listed"])
async def test_last_success_with_many_outages_listed(
    db: AsyncSession, others: int
) -> None:
    """Every minute, down ten days with nobody told; an outage 20 days ago was told.
    Other checks of the same site are down with it."""
    now = utc_now()
    agent, check = await setup_agent_with_check(db, interval_seconds=60)
    await _fill(db, check, agent, now - 20 * DAY, now - 19 * DAY, 60, False)
    await _fill(db, check, agent, now - 19 * DAY, now - 10 * DAY, 60, True)
    await _fill(db, check, agent, now - 10 * DAY, now, 60, False)
    more = [make_check(agent_id=agent.id) for _ in range(others)]
    db.add_all(more)
    await db.flush()
    for each in more:
        await _fill(db, each, agent, now - 9 * DAY, now, 7200, False)
        await _fill(db, each, agent, now - MIN, now, 60, False)
    alert, provider = await _alert(db, check, is_enabled=False)
    db.add(_down_notice(alert, provider, check, now - 20 * DAY))
    await db.flush()

    outages = (await _call(db, "what_happened", hours=24))["outages"]
    (outage,) = [each for each in outages if each["check_id"] == str(check.id)]
    seen = {k: outage[k] for k in ("state", "told", "duration_seconds")}
    assert not outage["told"], seen
    assert outage["duration_seconds"] < 11 * 86_400, seen


@pytest.mark.parametrize("late", [False, True], ids=["control", "late-older-notice"])
async def test_a_late_notice_about_an_older_result(
    db: AsyncSession, late: bool
) -> None:
    """Down 15 days and told at once. A resend 12 days ago was decided on a result
    another site had buffered since 25 days ago."""
    now = utc_now()
    check, (one, two) = await _replicate(db, 600, 2)
    await _fill(db, check, one, now - 26 * DAY, now - 15 * DAY, 600, True)
    await _fill(db, check, one, now - 15 * DAY, now, 600, False)
    other = now - 26 * DAY + 3 * MIN
    await _fill(db, check, two, other, now - 25 * DAY, 600, True)
    await _fill(db, check, two, now - 25 * DAY + 3 * MIN, now - 24 * DAY, 600, False)
    await _fill(db, check, two, now - 24 * DAY + 3 * MIN, now, 600, True)
    alert, provider = await _alert(db, check)
    db.add(_down_notice(alert, provider, check, now - 15 * DAY))
    if late:
        db.add(
            _down_notice(
                alert,
                provider,
                check,
                now - 25 * DAY + 3 * MIN,
                sent_at=now - 12 * DAY,
            )
        )
    await db.flush()

    (outage,) = (await _call(db, "what_happened", hours=24))["outages"]
    seen = {k: outage[k] for k in ("state", "told", "duration_seconds")}
    assert outage["told"], seen
    assert 14 * 86_400 < outage["duration_seconds"] < 16 * 86_400, seen


# ── Headlines ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("hostname", ["edge-7", None], ids=["control", "no-hostname"])
async def test_an_agent_with_no_name_is_not_deleted(
    db: AsyncSession, hostname: str | None
) -> None:
    agent = make_agent(agent_name=None, hostname=hostname)
    alert, provider = make_alert(name="Ops"), make_notification_provider()
    db.add_all([agent, alert, provider])
    await db.flush()
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=None,
            agent_id=agent.id,
            check_success=False,
            status="suppressed",
            notification_hash=AGENT_OFFLINE,
        )
    )
    await db.flush()
    (notice,) = (await _call(db, "what_happened", hours=1))["other_notices"]
    assert "deleted" not in notice["headline"].lower(), notice["headline"]


# ── Time ──────────────────────────────────────────────────────────────────────


async def _timed(
    db: AsyncSession, **arguments: int
) -> tuple[Any, list[tuple[float, str]]]:
    """The answer, and each statement's seconds, the slowest first."""
    took: list[tuple[float, str]] = []
    began: list[float] = []
    bind = (await db.connection()).sync_connection
    assert bind is not None

    def before(*_: Any) -> None:
        began.append(time.monotonic())

    def after(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        took.append((time.monotonic() - began.pop(), " ".join(statement.split())))

    event.listen(bind.engine, "before_cursor_execute", before)
    event.listen(bind.engine, "after_cursor_execute", after)
    try:
        answer = await _call(db, "what_happened", **arguments)
    finally:
        event.remove(bind.engine, "before_cursor_execute", before)
        event.remove(bind.engine, "after_cursor_execute", after)
    took.sort(reverse=True)
    return answer, took


# What a request's statement may take (the engine's statement_timeout).
_LIMIT_SECONDS = 5


async def _timed_in_quiet(
    db: AsyncSession, **arguments: int
) -> tuple[Any, list[tuple[float, str]]]:
    """`_timed`, asked up to three times while it takes too long: a plan that is too slow
    is so each time, a machine full of other tests is not."""
    for _ in range(3):
        answer, took = await _timed(db, **arguments)
        if took[0][0] < _LIMIT_SECONDS:
            break
    return answer, took


@pytest.mark.parametrize("sites", [2, 50], ids=["control", "fifty-sites"])
async def test_many_replicate_checks_down_everywhere(
    db: AsyncSession, sites: int
) -> None:
    """100 replicate checks down at every site for weeks, one result a day stored, so
    that each probe crosses many chunks."""
    now = utc_now()
    first, agents = await _replicate(db, 7200, sites)
    checks = [first] + [
        make_check(
            agent_id=agents[0].id,
            interval_seconds=7200,
            assignment_mode="replicate",
            agent_selector={"tags": ["edge"], "match": "all"},
        )
        for _ in range(99)
    ]
    db.add_all(checks[1:])
    await db.flush()
    # The answer is timed, not the 300,000 results written for it.
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    for week in range(9):
        await db.execute(
            text(
                "INSERT INTO check_results"
                " (id, timestamp, agent_id, check_id, success, latency_ms)"
                " SELECT gen_random_uuid(),"
                " CAST(:last AS timestamptz) - d * interval '1 day'"
                " - a.place * interval '1 second',"
                " a.id, c.id, false, 5"
                " FROM generate_series(CAST(:lo AS int), CAST(:hi AS int)) d,"
                " checks c,"
                " (SELECT id, row_number() OVER () AS place FROM agents"
                " WHERE NOT is_server) a"
            ),
            {"last": now - 90 * MIN, "lo": week * 7, "hi": week * 7 + 6},
        )
    alert, provider = await _alert(db, first)
    db.add(_down_notice(alert, provider, first, now - 60 * DAY))
    await db.flush()
    await db.execute(text("ANALYZE check_results"))

    answer, took = await _timed_in_quiet(db, hours=1, limit=100)
    assert answer["outage_count"] == 100
    assert took[0][0] < _LIMIT_SECONDS, took[0]


@pytest.mark.parametrize(
    ("sites", "by_success"),
    [(1, True), (10, True), (10, False)],
    ids=["control", "ten-sites", "ten-sites-not-by-success"],
)
async def test_minutely_replicate_checks_down_for_days(
    db: AsyncSession, sites: int, by_success: bool
) -> None:
    """Ten checks run each minute, down at every site for twelve days. The planner may
    pass over the index on success, by the rows it happened to sample: without that
    index the answer comes in time too."""
    now = utc_now()
    first, agents = await _replicate(db, 60, sites)
    checks = [first] + [
        make_check(
            agent_id=agents[0].id,
            assignment_mode="replicate",
            agent_selector={"tags": ["edge"], "match": "all"},
        )
        for _ in range(9)
    ]
    db.add_all(checks[1:])
    await db.flush()
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    for day in range(12):
        await db.execute(
            text(
                "INSERT INTO check_results"
                " (id, timestamp, agent_id, check_id, success, latency_ms)"
                " SELECT gen_random_uuid(), CAST(:last AS timestamptz)"
                " - m * interval '1 minute' - a.place * interval '1 second',"
                " a.id, c.id, false, 5"
                " FROM generate_series(CAST(:lo AS int), CAST(:hi AS int)) m,"
                " checks c,"
                " (SELECT id, row_number() OVER () AS place FROM agents"
                " WHERE NOT is_server) a"
            ),
            {"last": now, "lo": day * 1440, "hi": day * 1440 + 1439},
        )
    alert, provider = await _alert(db, first)
    db.add(_down_notice(alert, provider, first, now - 60 * DAY))
    await db.flush()
    if not by_success:
        await db.execute(text("DROP INDEX idx_check_results_success"))
    await db.execute(text("ANALYZE check_results"))

    answer, took = await _timed_in_quiet(db, hours=24)
    assert answer["outage_count"] == 10
    assert took[0][0] < _LIMIT_SECONDS, took[0]


async def test_a_target_may_hold_a_quote(db: AsyncSession) -> None:
    """The path of the quote-in-path case is one a check takes."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    token = (await make_mcp_token(db, "editor", ["*:read", "*:write"]))[1]
    target = f"https://shop.test/k/a'b/{SECRET}"
    async with mcp_client(token) as mcp:
        made = await mcp.call(
            "create_check",
            {
                "agent_id": str(agent.id),
                "display_name": "quoted",
                "check_type": "http",
                "target": target,
            },
        )
    assert made["target"] == target
