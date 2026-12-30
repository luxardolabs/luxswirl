"""Checks that have failed for months, each minute, cost a reader of outages little.

What that costs is counted, never timed: the periods read, and the rows fetched from the
results (`_rows_read`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from app.core.datetime_utils import utc_now
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.enum_model import AssignmentMode, OutageState, UserRole
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.services.core import outage_core_service
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.outage_core_service import OutageCoreService
from app.services.views.outages_view_service import kept_lists
from fixtures.factories import (
    make_agent,
    make_alert,
    make_check,
    make_check_result,
    make_notification_log,
    make_notification_provider,
)
from fixtures.outages import MINUTE, admin_api, keep_results_for
from fixtures.web_client import web_client_as
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# A run each ten minutes, for as long as results are kept.
EVERY = 10
KEPT = 89 * DAY


async def _dead(
    db: AsyncSession, last_up: list[int | None]
) -> tuple[list[UUID], datetime]:
    """A check for each of `last_up`, which passed that many days ago for the last time
    (None: never), and when the newest run was. Every day but the last seven is
    compressed, and none has statistics."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    checks = [
        make_check(agent_id=agent.id, interval_seconds=EVERY * 60) for _ in last_up
    ]
    db.add_all(checks)
    await db.flush()
    newest = utc_now() - MINUTE
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    await db.execute(
        text(
            "INSERT INTO check_results "
            "(id, check_id, agent_id, timestamp, success, latency_ms) "
            "SELECT gen_random_uuid(), c.id, :agent, "
            "  CAST(:newest AS timestamptz) - make_interval(mins => m), "
            "  m >= c.up * 1440, 5 "
            "FROM unnest(CAST(:ids AS uuid[]), CAST(:up AS int[])) AS c(id, up), "
            "  generate_series(0, :oldest, :every) AS m"
        ),
        {
            "agent": agent.id,
            "newest": newest,
            "every": EVERY,
            "oldest": KEPT // MINUTE,
            "ids": [check.id for check in checks],
            "up": [1000 if up is None else up for up in last_up],
        },
    )
    await db.execute(
        text(
            "SELECT compress_chunk(c, true) FROM show_chunks("
            "'check_results', older_than => INTERVAL '7 days') c"
        )
    )
    await db.execute(text("SET LOCAL statement_timeout = DEFAULT"))
    return [check.id for check in checks], newest


async def _rows_read(db: AsyncSession) -> int:
    """How many rows of the results this transaction has fetched, compressed ones by
    the batch of up to a thousand they are kept in."""
    return int(
        (
            await db.execute(
                text(
                    "SELECT COALESCE(SUM(seq_tup_read + idx_tup_fetch), 0) "
                    "FROM pg_stat_xact_all_tables "
                    "WHERE schemaname = '_timescaledb_internal'"
                )
            )
        ).scalar_one()
    )


async def _reading(db: AsyncSession, read: Callable[[], Awaitable[Any]]) -> tuple:
    """What `read` gives, and how many rows it fetched."""
    before = await _rows_read(db)
    found = await read()
    return found, await _rows_read(db) - before


async def test_checks_dead_for_months_are_dated_without_reading_each_failure(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each is dated from its first failure, however long ago; the ones that never
    passed, from the oldest result there is. No failure from before the day listed is
    read for it: the last success before that day says enough."""
    days = [2, 20, 45, 80, *[None] * 16]
    ids, newest = await _dead(db, days)
    runs = AsyncMock(wraps=OutageHistoryCRUD.failure_runs)
    ups = AsyncMock(wraps=OutageHistoryCRUD.last_successes)
    monkeypatch.setattr(OutageHistoryCRUD, "failure_runs", runs)
    monkeypatch.setattr(OutageHistoryCRUD, "last_successes", ups)

    happened = await InsightCoreService.what_happened(
        db, UserRole.VIEWER, 24, limit=100
    )

    assert runs.await_count == 1
    assert 1 <= ups.await_count < 10
    began = {outage.check_id: outage for outage in happened.outages}
    assert len(began) == len(ids)
    for check_id, up in zip(ids, days, strict=True):
        first = newest - (KEPT if up is None else up * DAY - EVERY * MINUTE)
        assert began[check_id].started_at == first, up
        assert began[check_id].state == OutageState.ONGOING
        assert began[check_id].start_known


async def test_whether_a_check_passed_before_an_outage_is_asked_from_its_start(
    db: AsyncSession,
) -> None:
    """It failed for months, passed, and fails again: the months are not read."""
    (check_id,), newest = await _dead(db, [None])
    await db.execute(
        text(
            "UPDATE check_results SET success = true "
            "WHERE check_id = :check AND timestamp = :at"
        ),
        {"check": check_id, "at": newest - HOUR},
    )
    asked = [(check_id, None, newest - 6 * DAY, newest - 50 * MINUTE)]
    told, rows = await _reading(db, lambda: OutageHistoryCRUD.passed_between(db, asked))
    assert told == [True]
    assert rows < 10


async def test_every_reading_is_planned_for_its_own_period(db: AsyncSession) -> None:
    """A plan made for any period opens every day there is, and PostgreSQL may take one
    after a statement has run five times on a connection."""
    await _dead(db, [2, None])
    seen: list[str] = []
    read = OutageHistoryCRUD.failure_runs

    async def looked_at(session: AsyncSession, *args: Any, **named: Any) -> Any:
        seen.append(await _setting(session))
        return await read(session, *args, **named)

    async def _setting(session: AsyncSession) -> str:
        return str(await session.scalar(text("SHOW plan_cache_mode")))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(OutageHistoryCRUD, "failure_runs", looked_at)
        await InsightCoreService.what_happened(db, UserRole.VIEWER, 72, limit=10)
    assert set(seen) == {"force_custom_plan"}
    assert await _setting(db) == "auto"


# ── An outage older than the results that are kept ─────────────────────────────


async def _down_for_weeks(
    db: AsyncSession, mode: AssignmentMode, *, new: str | None = None
) -> tuple[UUID, datetime]:
    """A check run each two hours that passed for five days and has failed for the forty
    since, the results of the last thirty kept; and when it first failed. One that is
    `new`, or whose agent is, has the results of its last twenty days alone, which are
    all there ever were."""
    now = utc_now()
    old = now - 100 * DAY
    agents = [make_agent(created_at=old), make_agent(created_at=old)]
    if new == "agent":
        agents[0].created_at = now - 21 * DAY
    db.add_all(agents)
    await db.flush()
    check = make_check(
        agent_id=agents[0].id,
        interval_seconds=7200,
        assignment_mode=mode,
        agent_selector=None
        if mode == AssignmentMode.MANUAL
        else {"agent_ids": [agent.agent_name for agent in agents]},
        created_at=now - 21 * DAY if new == "check" else old,
    )
    db.add(check)
    await db.flush()
    first = now - (20 if new else 40) * DAY
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agents[0].id,
            timestamp=first + 2 * n * HOUR,
            success=n < 0,
        )
        for n in range(0 if new else -60, (now - first) // (2 * HOUR))
    )
    await db.flush()
    return check.id, first


@pytest.mark.parametrize("dropped", [False, True], ids=["kept", "dropped"])
@pytest.mark.parametrize("run_by_run", [False, True], ids=["at_once", "run_by_run"])
@pytest.mark.parametrize("mode", list(AssignmentMode))
async def test_a_start_whose_results_are_dropped_is_not_said_to_be_known(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    mode: AssignmentMode,
    run_by_run: bool,
    dropped: bool,
) -> None:
    """Read run by run, as every replicate check is, and any whose last success could
    not be read in time."""
    _, first = await _down_for_weeks(db, mode)
    if dropped:
        await db.execute(text("SELECT drop_chunks('check_results', INTERVAL '30 d')"))
    if run_by_run:

        async def cut(session: AsyncSession, *_: Any, **__: Any) -> Any:
            await session.execute(text("SET LOCAL statement_timeout = 1"))
            await session.execute(text("SELECT pg_sleep(1)"))

        monkeypatch.setattr(OutageHistoryCRUD, "last_successes", cut)
    async with admin_api(db) as api:
        said = await api.get("checks/outages", hours=24)
    (outage,) = said["outages"]
    assert (datetime.fromisoformat(outage["started_at"]) == first) is not dropped
    assert outage["start_known"] is not dropped


async def test_the_page_says_that_such_an_outage_began_before(db: AsyncSession) -> None:
    await _down_for_weeks(db, AssignmentMode.REPLICATE)
    await db.execute(text("SELECT drop_chunks('check_results', INTERVAL '30 d')"))
    kept_lists.clear()
    async with web_client_as(db, "viewer") as http:
        page = await http.get("/outages")
    kept_lists.clear()
    row = page.text.split("<tbody>")[1]
    assert "Before" in row
    assert "More than" in row


@pytest.mark.parametrize(
    ("mode", "new"),
    [
        (AssignmentMode.MANUAL, "check"),
        (AssignmentMode.REPLICATE, "check"),
        (AssignmentMode.REPLICATE, "agent"),
    ],
)
async def test_one_that_never_passed_began_with_its_first_result(
    db: AsyncSession, mode: AssignmentMode, new: str
) -> None:
    """The check, or the agent that fails, was made since the oldest result kept."""
    await _down_for_weeks(db, AssignmentMode.MANUAL)
    check_id, first = await _down_for_weeks(db, mode, new=new)
    async with admin_api(db) as api:
        said = await api.get("checks/outages", hours=24)
    (outage,) = [each for each in said["outages"] if each["check_id"] == str(check_id)]
    assert datetime.fromisoformat(outage["started_at"]) == first
    assert outage["start_known"]


async def _down_daily(db: AsyncSession, *, days: int) -> datetime:
    """A check run once a day, made long ago, that has failed for so many days, with the
    results of seven kept: when it first failed. It runs later in the day than it is
    now, so the oldest result kept is within the last seven days."""
    now = utc_now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + DAY
    first = now + min(HOUR, (midnight - now) / 2) - days * DAY
    agent = make_agent(created_at=now - 100 * DAY)
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, interval_seconds=86_400, created_at=now - 100 * DAY
    )
    db.add(check)
    await db.flush()
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=first + n * DAY,
            success=n < 0,
        )
        for n in range(days - 40, days)
    )
    await db.flush()
    await keep_results_for(db, 7)
    return first


@pytest.mark.parametrize("hours", [24, 72, 168])
@pytest.mark.parametrize("days", [4, 30], ids=["kept", "dropped"])
async def test_a_list_as_long_as_results_are_kept_knows_no_more_than_a_short_one(
    db: AsyncSession, days: int, hours: int
) -> None:
    """The oldest failure kept is in the list of seven days, with nothing before it."""
    first = await _down_daily(db, days=days)
    async with admin_api(db) as api:
        (outage,) = (await api.get("checks/outages", hours=hours))["outages"]
    kept = days == 4
    assert outage["start_known"] is kept
    assert (datetime.fromisoformat(outage["started_at"]) == first) is kept


async def test_the_page_of_seven_days_says_before_as_the_others_do(
    db: AsyncSession,
) -> None:
    await _down_daily(db, days=30)
    kept_lists.clear()
    async with web_client_as(db, "viewer") as http:
        page = await http.get("/outages?hours=168")
    kept_lists.clear()
    row = page.text.split("<tbody>")[1]
    assert "Before" in row
    assert "More than" in row


async def _down_three_days(
    db: AsyncSession, case: str, kept_days: int
) -> tuple[UUID, UUID, datetime]:
    """A check that has failed for three days, on an install of a hundred with results
    kept for `kept_days`: it, the agent it fails at, and when it first failed. Before
    that it `passed`; it is replicate, and that agent was given it then (`given_to`);
    or it had not run (`had_not_run`)."""
    now = utc_now()
    old = now - 100 * DAY
    agents = [make_agent(created_at=old, first_seen=old) for _ in range(2)]
    db.add_all(agents)
    await db.flush()
    replicate = case == "given_to"
    check = make_check(
        agent_id=agents[0].id,
        interval_seconds=1800,
        created_at=old,
        assignment_mode="replicate" if replicate else "manual",
        agent_selector={"agent_ids": [agent.agent_name for agent in agents]}
        if replicate
        else None,
    )
    other = make_check(agent_id=agents[0].id, interval_seconds=86_400, created_at=old)
    db.add_all([check, other])
    await db.flush()
    failing = agents[1 if replicate else 0]
    first = now - 3 * DAY + MINUTE
    ran = [(other, agents[0], now - (n + 0.5) * DAY, True) for n in range(kept_days)]
    ran += [(check, failing, first + n * HOUR / 2, False) for n in range(3 * 48)]
    if replicate:
        up = timedelta(seconds=7)
        ran += [(check, agents[0], now - n * HOUR - up, True) for n in range(20 * 24)]
    if case == "passed":
        ran.append((check, failing, first - HOUR / 2, True))
    db.add_all(
        make_check_result(
            check_id=each.id, agent_id=agent.id, timestamp=at, success=passed
        )
        for each, agent, at, passed in ran
    )
    await db.flush()
    return check.id, failing.id, first


@pytest.mark.parametrize("kept_days", [90, 30])
@pytest.mark.parametrize("case", ["passed", "given_to", "had_not_run"])
async def test_each_list_says_the_same_of_one_start(
    db: AsyncSession, case: str, kept_days: int
) -> None:
    """Known by the success before it, or since nothing at all came before it for longer
    than an outage goes on through a silence; with fewer days kept, it is not."""
    _, _, first = await _down_three_days(db, case, kept_days)
    said = set()
    async with admin_api(db) as api:
        for hours in (24, 72, 168):
            (outage,) = (await api.get("checks/outages", hours=hours))["outages"]
            said.add((outage["started_at"], outage["start_known"]))
    ((started_at, start_known),) = said
    assert datetime.fromisoformat(started_at) == first
    assert start_known is (case == "passed" or kept_days == 90)


@pytest.mark.parametrize("hours", [24, 168])
@pytest.mark.parametrize("notice_days", [20, 45], ids=["results_kept", "dropped"])
async def test_a_notification_dates_a_start_only_from_before_the_results_kept(
    db: AsyncSession, notice_days: int, hours: int
) -> None:
    """The results of the last thirty days are all there: one sent in those about the
    check is of another outage, whose results say so. One from before may be of this:
    somebody was told that it is down, and nobody since that it is up."""
    check_id, _, first = await _down_three_days(db, "given_to", 30)
    alert, provider = make_alert(), make_notification_provider()
    db.add_all([alert, provider])
    await db.flush()
    told_at = utc_now() - notice_days * DAY
    db.add(
        make_notification_log(
            alert_id=alert.id,
            notification_provider_id=provider.id,
            check_result_id=None,
            check_result_timestamp=told_at,
            check_id=check_id,
            check_success=False,
            sent_at=told_at,
            notification_hash="status:down",
            reached=True,
        )
    )
    await db.flush()
    async with admin_api(db) as api:
        (outage,) = (await api.get("checks/outages", hours=hours))["outages"]
    dropped = notice_days == 45
    assert outage["told"] is dropped
    assert datetime.fromisoformat(outage["started_at"]) == (
        told_at if dropped else first
    )
    assert not outage["start_known"]


# ── A database that is slow throughout ────────────────────────────────────────


class _CutOff(Exception):
    sqlstate = "57014"


class _SlowDatabase:
    """Takes two seconds for each hour of results a statement by one of `readers` reads,
    which one may take three for, on a clock of its own. One about a single check is
    quick unless `one_check`."""

    def __init__(
        self, patch: pytest.MonkeyPatch, *readers: str, one_check: bool = True
    ) -> None:
        self.spent = 0.0
        self.one_check = one_check
        for reader in readers:
            self._slow(patch, reader)
        patch.setattr(
            outage_core_service, "time", SimpleNamespace(monotonic=lambda: self.spent)
        )

    def _slow(self, patch: pytest.MonkeyPatch, reader: str) -> None:
        read = getattr(OutageHistoryCRUD, reader)

        async def slow(session: AsyncSession, *args: Any, **named: Any) -> Any:
            start = named["start"] if reader == "failure_runs" else args[-1]
            takes = 2 * (((named["until"] or utc_now()) - start) / HOUR)
            if named.get("check_ids") and not self.one_check:
                takes = 0.05
            self.spent += min(takes, 3)
            if takes > 3:
                raise DBAPIError("SELECT", None, _CutOff())
            return await read(session, *args, **named)

        patch.setattr(OutageHistoryCRUD, reader, slow)


async def test_a_window_is_read_for_so_long_and_the_answer_says_that_it_was_cut(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    down, _ = await _fleet(db, AssignmentMode.MANUAL)
    slow = _SlowDatabase(monkeypatch, "failure_runs")
    happened = await InsightCoreService.what_happened(
        db, UserRole.VIEWER, 168, limit=10
    )
    assert slow.spent < 60
    assert not happened.counted_all
    # What was read is told of.
    assert happened.outage_count == 2
    (outage,) = [each for each in happened.outages if each.check_id == down]
    assert outage.began_earlier


async def test_a_last_success_is_looked_for_no_longer_than_that(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    down, _ = await _fleet(db, AssignmentMode.MANUAL)
    slow = _SlowDatabase(monkeypatch, "last_successes")
    now = utc_now()
    found = await OutageCoreService.last_up(db, [down], now - 80 * DAY, now)
    assert slow.spent < 15
    # Neither found nor said to have none.
    assert found == ({}, set())


@pytest.mark.parametrize("one_too", [True, False], ids=["all_slow", "one_is_fast"])
@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_a_request_that_reads_twice_has_one_time_for_both(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, method: str, one_too: bool
) -> None:
    """The outage somebody is on, then the list: nginx gives them a minute together.
    What was stored is answered as stored, and the list holds what could be read."""
    down, began = await _fleet(db, AssignmentMode.MANUAL)
    if method == "DELETE":
        db.add(
            OutageAcknowledgement(
                check_id=down,
                failed_at=began + 70 * HOUR,
                acknowledged_at=utc_now(),
                acknowledged_by="ada",
            )
        )
        await db.flush()
    slow = _SlowDatabase(
        monkeypatch, "failure_runs", "last_successes", one_check=one_too
    )
    kept_lists.clear()
    async with web_client_as(db, "viewer") as http:
        asked = {"started_at": (began + 70 * HOUR).isoformat()}
        answer = await http.request(
            method,
            f"/outages/{down}/acknowledgement",
            params={"hours": 168, **(asked if method == "DELETE" else {})},
            data=asked if method == "POST" else None,
        )
    kept_lists.clear()
    assert answer.status_code == 200, answer.text
    assert slow.spent < 50
    stored = await db.scalar(select(func.count()).select_from(OutageAcknowledgement))
    assert stored == (method == "POST")
    assert "could not be read in time" in answer.text
    assert "1 going on now" in answer.text


# ── A statement that is cut off all the same ──────────────────────────────────


@asynccontextmanager
async def _cut_off(
    db: AsyncSession, patch: pytest.MonkeyPatch, reader: str, longest: timedelta
):
    """Under a short limit, any reading by `reader` of more than `longest` runs past it:
    the lengths asked for, as they come."""
    asked: list[timedelta] = []
    read = getattr(OutageHistoryCRUD, reader)

    async def slow(session: AsyncSession, *args: Any, **named: Any) -> Any:
        start = named.get("start") or args[-1 if reader == "failure_runs" else 1]
        length = (named.get("until") or utc_now()) - start
        asked.append(length)
        if length > longest:
            await session.execute(text("SELECT pg_sleep(10)"))
        return await read(session, *args, **named)

    patch.setattr(OutageHistoryCRUD, reader, slow)
    await db.execute(text("SET LOCAL statement_timeout = '1s'"))
    yield asked
    await db.execute(text("SET LOCAL statement_timeout = DEFAULT"))


async def _fleet(db: AsyncSession, mode: AssignmentMode) -> tuple[UUID, datetime]:
    """A check that has failed each hour for three days, and one that was down for five
    minutes an hour ago."""
    agents = [make_agent(), make_agent()]
    db.add_all(agents)
    await db.flush()
    down, was = (
        make_check(
            agent_id=agents[0].id,
            interval_seconds=every,
            display_name=name,
            assignment_mode=mode,
            agent_selector=None
            if mode == AssignmentMode.MANUAL
            else {"agent_ids": [agent.agent_name for agent in agents]},
        )
        for name, every in (("down", 3600), ("was down", 60))
    )
    db.add_all([down, was])
    await db.flush()
    newest = utc_now() - 5 * MINUTE
    db.add_all(
        make_check_result(
            check_id=check.id, agent_id=agents[0].id, timestamp=at, success=passed
        )
        for check, at, passed in [
            *((down, newest - n * HOUR, n > 72) for n in range(80)),
            *((was, newest - n * MINUTE, not 60 <= n < 65) for n in range(70)),
        ]
    )
    await db.flush()
    return down.id, newest - 72 * HOUR


async def test_a_part_that_takes_too_long_is_read_in_shorter_ones(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    down, began = await _fleet(db, AssignmentMode.MANUAL)
    async with _cut_off(db, monkeypatch, "failure_runs", 8 * HOUR) as asked:
        happened = await InsightCoreService.what_happened(
            db, UserRole.VIEWER, 24, limit=10
        )
    assert asked[0] > 8 * HOUR
    assert happened.counted_all
    assert happened.outage_count == 2
    (outage,) = [each for each in happened.outages if each.check_id == down]
    assert (outage.started_at, outage.start_known) == (began, True)


async def test_the_page_opens_when_nothing_can_be_read_in_time(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It lists the check that is down, says that it began before then, and that there
    may be more."""
    await _fleet(db, AssignmentMode.MANUAL)
    kept_lists.clear()
    async with (
        _cut_off(db, monkeypatch, "failure_runs", timedelta(0)),
        _cut_off(db, monkeypatch, "last_successes", timedelta(0)),
        web_client_as(db, "viewer") as http,
    ):
        page = await http.get("/outages")
    kept_lists.clear()
    assert page.status_code == 200
    assert "Before" in page.text.split("<tbody>")[1]
    assert "1 going on now" in page.text
    assert "could not be read in time" in page.text


async def test_a_page_that_could_read_nothing_never_says_that_nothing_was_down(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept_lists.clear()
    async with (
        _cut_off(db, monkeypatch, "failure_runs", timedelta(0)),
        web_client_as(db, "viewer") as http,
    ):
        page = await http.get("/outages")
    kept_lists.clear()
    assert page.status_code == 200
    assert "could not be read in time" in page.text
    assert "No check was down" not in page.text


async def test_a_last_success_that_cannot_be_read_in_time_is_not_said_to_be_none(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    down, _ = await _fleet(db, AssignmentMode.MANUAL)
    (read,) = (await InsightCoreService.fleet_health(db)).down
    assert (read.check_id, read.last_success_known) == (down, True)
    assert read.last_success_at is not None
    async with _cut_off(db, monkeypatch, "last_successes", timedelta(0)):
        (cut,) = (await InsightCoreService.fleet_health(db)).down
    assert (cut.last_success_at, cut.last_success_known) == (None, False)


async def test_flapping_checks_that_cannot_be_read_in_time_are_said_to_be_missing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fleet(db, AssignmentMode.MANUAL)
    assert (await InsightCoreService.fleet_health(db)).flapping_counted_all
    async with _cut_off(db, monkeypatch, "failure_runs", timedelta(0)):
        cut = await InsightCoreService.fleet_health(db)
    assert not cut.flapping_counted_all


@pytest.mark.parametrize("mode", [AssignmentMode.MANUAL, AssignmentMode.REPLICATE])
async def test_a_start_that_cannot_be_read_in_time_is_said_to_be_missing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: AssignmentMode
) -> None:
    """The window is read; what came before it is not."""
    down, began = await _fleet(db, mode)
    since = utc_now() - DAY
    read = OutageHistoryCRUD.failure_runs

    async def slow(session: AsyncSession, *args: Any, **named: Any) -> Any:
        if (named.get("start") or args[0]) < since - MINUTE:
            await session.execute(text("SELECT pg_sleep(10)"))
        return await read(session, *args, **named)

    monkeypatch.setattr(OutageHistoryCRUD, "failure_runs", slow)
    async with (
        _cut_off(db, monkeypatch, "last_successes", timedelta(0)),
        admin_api(db) as api,
    ):
        said = await api.get("checks/outages", hours=24)
    assert said["counted_all"]
    (outage,) = [each for each in said["outages"] if each["check_id"] == str(down)]
    assert outage["began_earlier"] and not outage["start_known"]
    assert datetime.fromisoformat(outage["started_at"]) > began


async def test_the_search_for_starts_ends_in_its_time(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    down, began = await _fleet(db, AssignmentMode.REPLICATE)
    now = utc_now()
    known = await OutageCoreService.begun_since(db, now - HOUR, now)
    (span,) = known.by_check[down]
    monkeypatch.setattr(outage_core_service, "STARTS_SECONDS", 0)
    assert await OutageCoreService.find_starts(db, known, [span], now) == [
        (span, span.started_at)
    ]
    assert span.started_at > began and not span.dated


async def test_the_rest_is_told_when_the_first_part_alone_was_read(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever had not ended by the moment it is known from is there."""
    down, _ = await _fleet(db, AssignmentMode.MANUAL)
    now = utc_now()
    read = OutageHistoryCRUD.failure_runs

    async def slow(session: AsyncSession, *args: Any, **named: Any) -> Any:
        if named["start"] < now - DAY - MINUTE:
            await session.execute(text("SELECT pg_sleep(10)"))
        return await read(session, *args, **named)

    monkeypatch.setattr(OutageHistoryCRUD, "failure_runs", slow)
    await db.execute(text("SET LOCAL statement_timeout = '1s'"))
    known = await OutageCoreService.begun_since(db, now - 7 * DAY, now)
    assert now - known.known_since == pytest.approx(DAY, abs=MINUTE)
    (span,) = known.by_check[down]
    assert span.began_earlier
    assert len(known.by_check) == 2


async def test_who_was_on_it_is_told_when_that_cannot_be_read(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given before the oldest result kept: nothing says that it was another outage's."""
    down, began = await _fleet(db, AssignmentMode.MANUAL)
    db.add(
        OutageAcknowledgement(
            check_id=down,
            failed_at=began - 5 * DAY,
            acknowledged_at=began - 5 * DAY,
            acknowledged_by="somebody",
        )
    )
    await db.flush()

    async def slow(session: AsyncSession, *_: Any) -> Any:
        await session.execute(text("SELECT pg_sleep(10)"))

    monkeypatch.setattr(OutageHistoryCRUD, "passed_between", slow)
    await db.execute(text("SET LOCAL statement_timeout = '1s'"))
    happened = await InsightCoreService.what_happened(db, UserRole.VIEWER, 24, limit=10)
    (outage,) = [each for each in happened.outages if each.check_id == down]
    assert outage.acknowledgement is not None
