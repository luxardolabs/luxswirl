"""The outages read from the database are the ones the results hold.

`OutageHistoryCRUD.failure_runs` reads few results on purpose, so what it finds is held
to two others that cannot be wrong in its way: the outages worked out in Python from
every result, and those of a plainer statement (`_PLAIN`) that reads them all. The plain
one ends a run by its own agent's success alone, also for a check that runs in one place;
the two are held to each other where no other agent passed meanwhile.

The outages are worked out from the whole history, and a window only shows a part of
them: whatever period reads one, it began when it did.
"""

from __future__ import annotations

import random
from bisect import bisect
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from operator import attrgetter
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from app.core.datetime_utils import utc_now
from app.core.exceptions import OutageNotOngoingException
from app.core.liveness import silent_after
from app.core.outage_span import OutageSpan, outage_spans
from app.crud import outage_history_crud
from app.crud.long_read_crud import LongReadCRUD
from app.crud.outage_history_crud import OutageHistoryCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode, UserRole
from app.models.outage_acknowledgement_model import OutageAcknowledgement
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.outage_acknowledgement_core_service import (
    OutageAcknowledgementCoreService,
)
from app.services.core.outage_core_service import OutageCoreService
from fixtures.factories import make_agent, make_check
from fixtures.outages import MINUTE, admin_api, keep_results_for
from sqlalchemy import bindparam, func, insert, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECOND = timedelta(seconds=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
REPLICATE = AssignmentMode.REPLICATE

_PLAIN = """
    WITH counted AS (
        SELECT
            check_id,
            agent_id,
            time_bucket(INTERVAL '1 hour', timestamp) AS hour,
            COUNT(*) AS results,
            COUNT(*) FILTER (WHERE NOT success) AS failed,
            MIN(timestamp) AS first_at,
            MAX(timestamp) AS last_at
        FROM check_results
        WHERE timestamp >= :since
        GROUP BY 1, 2, 3
    ),
    hours AS (
        SELECT
            h.*,
            failed = results AND (
                c.assignment_mode = 'replicate'
                OR COUNT(*) OVER (PARTITION BY h.check_id, h.hour) = 1
            ) AS whole
        FROM counted h
        JOIN checks c ON c.id = h.check_id
    ),
    pieces AS (
        SELECT check_id, agent_id, first_at, last_at, results
        FROM hours
        WHERE whole
        UNION ALL
        SELECT r.check_id, r.agent_id, r.timestamp, r.timestamp, 1
        FROM hours h
        JOIN check_results r
            ON r.check_id = h.check_id
            AND r.agent_id = h.agent_id
            AND time_bucket(INTERVAL '1 hour', r.timestamp) = h.hour
        WHERE h.failed > 0 AND NOT h.whole
            AND NOT r.success AND r.timestamp >= :since
    ),
    newest AS MATERIALIZED (
        SELECT * FROM pieces ORDER BY last_at DESC LIMIT :most
    ),
    linked AS (
        SELECT
            *,
            LAG(last_at) OVER (
                PARTITION BY check_id, agent_id ORDER BY first_at
            ) AS before
        FROM newest
    ),
    numbered AS (
        SELECT
            l.check_id, l.agent_id, l.first_at, l.last_at, l.results,
            COUNT(*) FILTER (
                WHERE l.before IS NULL
                    OR l.first_at - l.before > make_interval(
                        secs => 60 + 3 * COALESCE(NULLIF(c.interval_seconds, 0), 60)
                    )
                    OR EXISTS (
                        SELECT 1 FROM check_results s
                        WHERE s.check_id = l.check_id
                            AND s.agent_id = l.agent_id
                            AND s.timestamp > l.before
                            AND s.timestamp < l.first_at
                            AND s.success
                    )
            ) OVER (
                PARTITION BY l.check_id, l.agent_id ORDER BY l.first_at
            ) AS run
        FROM linked l
        JOIN checks c ON c.id = l.check_id
    ),
    runs AS (
        SELECT
            check_id,
            agent_id,
            MIN(first_at) AS started_at,
            MAX(last_at) AS last_failed_at,
            CAST(SUM(results) AS bigint) AS failures
        FROM numbered
        GROUP BY check_id, agent_id, run
    )
    SELECT
        newest_runs.*,
        a.clock_behind_seconds AS behind_seconds,
        (SELECT COUNT(*) FROM newest) AS pieces,
        (
            SELECT n.timestamp FROM check_results n
            WHERE n.check_id = newest_runs.check_id
                AND n.timestamp > newest_runs.last_failed_at
                AND n.success
                AND (
                    c.assignment_mode <> 'replicate'
                    OR n.agent_id = newest_runs.agent_id
                )
            ORDER BY n.timestamp LIMIT 1
        ) AS ended_at,
        CAST(NULL AS timestamptz) AS failed_before,
        CAST(NULL AS timestamptz) AS goes_on_at
    FROM (
        SELECT * FROM runs
        ORDER BY started_at DESC, check_id LIMIT :limit
    ) newest_runs
    JOIN checks c ON c.id = newest_runs.check_id
    JOIN agents a ON a.id = newest_runs.agent_id
    ORDER BY newest_runs.started_at DESC, newest_runs.check_id
"""


@dataclass(frozen=True)
class Ran:
    """One result: when, whether it passed, and at which agent."""

    at: datetime
    passed: bool
    agent: Agent


@dataclass
class Down:
    """An outage as the results hold it."""

    failed: list[datetime]
    ended_at: datetime | None = None
    # How far it reaches: nothing has ended it when none.
    until: datetime | None = None


@dataclass
class Seen:
    """What a window shows of an outage."""

    started_at: datetime
    last_failed_at: datetime
    failures: int
    ended_at: datetime | None
    began_earlier: bool
    whole: Down = field(repr=False)


def _runs(ran: Iterable[Ran]) -> list[Down]:
    """The failures with no success between them, one after another."""
    found: list[Down] = []
    for each in sorted(ran, key=attrgetter("at")):
        going_on = found and found[-1].until is None
        if each.passed and going_on:
            found[-1].ended_at = found[-1].until = each.at
        elif not each.passed and going_on:
            found[-1].failed.append(each.at)
        elif not each.passed:
            found.append(Down([each.at]))
    return found


def _beside(ran: Sequence[Ran]) -> set[datetime]:
    """The successes that ended nothing, of a check that has one place now: between two
    failures of an agent in a row, all by agents that took turns with it then. An agent
    did where it ran one to three times between those two and in two more, at least, of
    the two gaps before and after between the first one's results."""
    found: set[datetime] = set()
    for agent in {each.agent.id for each in ran}:
        own = sorted((r for r in ran if r.agent.id == agent), key=attrgetter("at"))
        starts = [each.at for each in own]
        gaps: dict[int, list[Ran]] = defaultdict(list)
        for each in ran:
            place = bisect(starts, each.at) - 1
            if each.agent.id != agent and 0 <= place < len(own) - 1:
                gaps[place].append(each)
        turns = Counter((place, r.agent.id) for place in gaps for r in gaps[place])
        for place, between in gaps.items():
            up = [each for each in between if each.passed]
            if own[place].passed or own[place + 1].passed:
                continue
            if all(
                turns[place, r.agent.id] <= 3
                and sum(
                    1 <= turns[near, r.agent.id] <= 3
                    for near in range(place - 2, place + 3)
                )
                >= 3
                for r in up
            ):
                found |= {each.at for each in up}
    return found


def _outages(check: Check, ran: Sequence[Ran], now: datetime) -> list[Down]:
    """The check's outages, oldest first, from every one of its results."""
    if check.assignment_mode != REPLICATE:
        beside = _beside(ran)
        return _runs(each for each in ran if each.at not in beside)
    runs = []
    for agent in {each.agent.id for each in ran}:
        of_agent = _runs(each for each in ran if each.agent.id == agent)
        # One that went silent while it failed holds nothing open.
        for run in of_agent:
            silent = now - run.failed[-1] > silent_after(check.interval_seconds)
            if run.until is None and silent:
                run.until = run.failed[-1]
        runs += of_agent
    found: list[Down] = []
    for run in sorted(runs, key=lambda run: run.failed[0]):
        last = found[-1] if found else None
        if last is None or (last.until is not None and run.failed[0] > last.until):
            found.append(run)
            continue
        last.failed = sorted([*last.failed, *run.failed])
        open_still = last.until is None or run.until is None
        ends = [end for end in (last.ended_at, run.ended_at) if end is not None]
        last.until = (
            None
            if last.until is None or run.until is None
            else max(last.until, run.until)
        )
        last.ended_at = None if open_still or not ends else max(ends)
        if last.ended_at is not None and last.ended_at < last.failed[-1]:
            last.ended_at = None
    return found


def _seen(outages: Sequence[Down], since: datetime) -> list[Seen]:
    """What a window from `since` on shows of `outages`, newest first."""
    return [
        Seen(
            shown[0], shown[-1], len(shown), each.ended_at, each.failed[0] < since, each
        )
        for each in reversed(outages)
        if (shown := [at for at in each.failed if at >= since])
    ]


def _truth(
    check: Check, ran: Sequence[Ran], since: datetime, now: datetime
) -> list[Seen]:
    return _seen(_outages(check, ran, now), since)


def _told(outages: Iterable[Seen | OutageSpan]) -> list[tuple[Any, ...]]:
    return [
        (
            each.started_at,
            each.last_failed_at,
            each.failures,
            each.ended_at,
            each.began_earlier,
        )
        for each in outages
    ]


def _apart_from(
    some: Sequence[tuple[Any, ...]], outages: Sequence[tuple[Any, ...]]
) -> list[tuple[Any, ...]]:
    """Those of `outages` that touch none of `some`."""
    return [
        each
        for each in outages
        if not any(each[0] <= one[1] and one[0] <= each[1] for one in some)
    ]


async def _plain(
    db: AsyncSession, checks: dict[UUID, Check], since: datetime, now: datetime
) -> dict[UUID, list[OutageSpan]]:
    given = {"since": since, "limit": 5000, "most": 100_000}
    return outage_spans(
        list((await db.execute(text(_PLAIN), given)).all()), checks, now, since
    )


async def _store(db: AsyncSession, check: Check, ran: Sequence[Ran]) -> None:
    rows = [
        {
            "id": uuid4(),
            "check_id": check.id,
            "agent_id": each.agent.id,
            "timestamp": each.at,
            "success": each.passed,
            "latency_ms": 1.0,
        }
        for each in ran
    ]
    if rows:
        await db.execute(insert(CheckResult), rows)


async def _checks(
    db: AsyncSession, made: Sequence[tuple[str, int]]
) -> tuple[list[Agent], list[Check]]:
    """A check of each (mode, interval in seconds), and three agents."""
    agents = [make_agent() for _ in range(3)]
    db.add_all(agents)
    await db.flush()
    names = {"agent_ids": [agent.agent_name for agent in agents]}
    checks = [
        make_check(
            agent_id=agents[0].id,
            interval_seconds=every,
            assignment_mode=mode,
            agent_selector=None if mode == AssignmentMode.MANUAL else names,
        )
        for mode, every in made
    ]
    db.add_all(checks)
    await db.flush()
    return agents, checks


def _moments(
    rng: random.Random, every: int, since: datetime, now: datetime
) -> list[datetime]:
    """When one agent ran a check: its interval, held up and skipped now and then, for
    as long as a few hundred runs last, about one of the window's edges. A run falls on
    the edge itself now and then."""
    edges = [since, now, now - DAY, now - 3 * DAY, now - 7 * DAY]
    edge = rng.choice(edges)
    at = edge - every * rng.choice([5, 50, 250]) * timedelta(seconds=1)
    if rng.random() < 0.5:
        at += rng.random() * timedelta(seconds=every)
    if every >= 1800:
        # Few enough to fill the window.
        at = since - rng.random() * 30 * HOUR
    moments = []
    for _ in range(400):
        if at > now:
            break
        moments.append(at)
        at += timedelta(seconds=every)
        if rng.random() < 0.1:
            at += timedelta(seconds=every * rng.choice([0.05, 1, 2]))
        if rng.random() < 0.01:
            at += rng.random() * 5 * HOUR
    return moments


def _history(
    rng: random.Random,
    check: Check,
    agents: Sequence[Agent],
    since: datetime,
    now: datetime,
) -> list[Ran]:
    """A check's results, failing in one of a few ways. Its interval may have been
    another then, and one that has one place now may have been replicate."""
    assert check.interval_seconds is not None
    every = rng.choice([check.interval_seconds] * 3 + [rng.choice(INTERVALS)])
    turns = rng.choice([0.02, 0.1, 0.3, 0.6])
    replicate = check.assignment_mode == REPLICATE or rng.random() < 0.25
    moves = 0 if replicate else rng.choice([0, 0.05, 0.5])
    found: dict[datetime, Ran] = {}
    for first in agents if replicate else agents[:1]:
        passed, agent = rng.random() < 0.7, first
        for at in _moments(rng, every, since, now):
            if rng.random() < turns:
                passed = not passed
            if rng.random() < moves:
                agent = rng.choice(agents)
            # A check has one result at a time.
            found.setdefault(at, Ran(at, passed, agent))
            if rng.random() < moves:
                # It moves away and back before its next run, and runs there at once.
                there = at + rng.random() * timedelta(seconds=every)
                if there < now:
                    found.setdefault(
                        there, Ran(there, rng.random() < 0.7, rng.choice(agents))
                    )
    return list(found.values())


INTERVALS = (20, 60, 300, 900, 1200, 1800, 2400, 3600, 5400, 7200, 21_600)


@pytest.mark.parametrize("seed", range(8))
async def test_the_outages_read_are_the_ones_the_results_hold(
    db: AsyncSession, seed: int
) -> None:
    rng = random.Random(seed)
    now = utc_now()
    since = now - rng.choice([6, 24, 48, 72, 168, 400]) * HOUR
    agents, checks = await _checks(
        db, [(mode, rng.choice(INTERVALS)) for mode in AssignmentMode for _ in range(6)]
    )
    ran = {check.id: _history(rng, check, agents, since, now) for check in checks}
    late = {}
    for check in checks:
        # Some arrive late, into days that are compressed by then.
        shuffled = rng.sample(ran[check.id], len(ran[check.id]))
        late[check.id] = shuffled[: len(shuffled) // 20]
        await _store(db, check, shuffled[len(shuffled) // 20 :])
    if seed % 2:
        await db.execute(
            text(
                "SELECT compress_chunk(c, true) FROM show_chunks("
                "'check_results', older_than => INTERVAL '2 days') c"
            )
        )
    for check in checks:
        await _store(db, check, late[check.id])

    by_id = {check.id: check for check in checks}
    known = await OutageCoreService.begun_since(db, since, now)
    first = min(each.at for of_check in ran.values() for each in of_check)
    plain = await _plain(db, by_id, first, now)

    assert known.known_since == since
    for check in checks:
        named = f"{check.assignment_mode}, every {check.interval_seconds} s"
        whole = _outages(check, ran[check.id], now)
        assert _told(known.by_check.get(check.id, [])) == _told(_seen(whole, since)), (
            named
        )
        truth = _told(_seen(whole, first))
        if check.assignment_mode == REPLICATE:
            assert _told(plain.get(check.id, [])) == truth, named
            continue
        # Where neither tells one across a success, the two tell the same.
        passed = [each.at for each in ran[check.id] if each.passed]
        told = _told(plain.get(check.id, []))
        across = [
            each
            for each in truth + told
            if any(each[0] < at < each[1] for at in passed)
        ]
        assert _apart_from(across, told) == _apart_from(across, truth), named


@pytest.mark.parametrize("seed", [*range(500, 540), 20029, 20252, 20430, 20741])
async def test_an_outage_is_the_same_whatever_period_reads_it(
    db: AsyncSession, seed: int
) -> None:
    """Its start, its end and who is on it, read over a day, three and seven, as the
    page's lists are, over a report's 30 and 90 days and over a schedule's 31."""
    rng = random.Random(seed)
    now = utc_now()
    agents, checks = await _checks(
        db, [(mode, rng.choice(INTERVALS)) for mode in AssignmentMode for _ in range(6)]
    )
    whole, named = {}, {}
    for check in checks:
        # The histories lie about the edge of one of the periods, or fill a longer one.
        edge = now - rng.choice([24, 72, 168, 330, 720, 744]) * HOUR
        ran = _history(rng, check, agents, edge, now)
        await _store(db, check, ran)
        whole[check.id] = _outages(check, ran, now)
        for down in whole[check.id]:
            if rng.random() < 0.5:
                failed_at = rng.choice(down.failed)
                named[check.id, down.failed[0]] = f"{down.failed[0]}"
                db.add(
                    OutageAcknowledgement(
                        check_id=check.id,
                        failed_at=failed_at,
                        acknowledged_at=failed_at,
                        acknowledged_by=f"{down.failed[0]}",
                    )
                )
    await db.flush()
    assert named

    for days in (1, 3, 7, 30, 31, 90):
        since = now - days * DAY
        known = await OutageCoreService.begun_since(db, since, now)
        listed = [span for of_check in known.by_check.values() for span in of_check]
        await OutageCoreService.find_starts(db, known, listed, now)
        on_it = await OutageAcknowledgementCoreService.of_outages(
            db, known.by_check, list(known.by_check)
        )
        for check in checks:
            shown = _seen(whole[check.id], since)
            assert [
                (
                    span.started_at,
                    span.last_failed_at,
                    span.ended_at,
                    on_it[id(span)].acknowledged_by if id(span) in on_it else None,
                )
                for span in known.by_check.get(check.id, [])
            ] == [
                (
                    each.whole.failed[0],
                    each.last_failed_at,
                    each.ended_at,
                    named.get((check.id, each.whole.failed[0])),
                )
                for each in shown
            ], f"{days} d, {check.assignment_mode}, every {check.interval_seconds} s"


@pytest.mark.parametrize("seed", range(40))
async def test_a_start_from_weeks_ago_is_the_one_the_results_hold(
    db: AsyncSession, seed: int
) -> None:
    """Down for up to twelve weeks, at agents that took turns or ran it beside each
    other once, silent for a while now and then: dated from its first failure, from the
    last success before it or run by run."""
    rng = random.Random(seed)
    now = utc_now()
    agents, checks = await _checks(
        db,
        [
            (rng.choice([AssignmentMode.MANUAL, AssignmentMode.DISTRIBUTE]), 7200)
            for _ in range(12)
        ],
    )
    whole = {}
    for check in checks:
        first = now - rng.uniform(1.5, 84) * DAY
        beside = agents[: rng.choice([1, 1, 2, 3])]
        # Those that ran beside the first one stopped at some time.
        stopped = {agent.id: first + rng.uniform(-2, 20) * DAY for agent in beside[1:]}
        moves = rng.choice([0, 0, 0.02, 0.3])
        ran: dict[datetime, Ran] = {}
        for place, agent in enumerate(beside):
            at, runs_at = first - rng.uniform(1, 5) * DAY + place * 7 * MINUTE, agent
            while at < now and at < stopped.get(agent.id, now):
                if place == 0 and rng.random() < moves:
                    runs_at = rng.choice(agents)
                up = at < first if place == 0 else rng.random() < 0.8
                if place == 0 and rng.random() < 0.02:
                    up = not up
                ran.setdefault(at, Ran(at, up, runs_at))
                at += rng.choice([1, 1, 1, 1, 1.5]) * 2 * HOUR
                if rng.random() < 0.01:
                    at += rng.uniform(1, 15) * DAY
        await _store(db, check, list(ran.values()))
        whole[check.id] = _outages(check, list(ran.values()), now)
    if seed % 2:
        await db.execute(
            text(
                "SELECT compress_chunk(c, true) FROM show_chunks("
                "'check_results', older_than => INTERVAL '7 days') c"
            )
        )

    known = await OutageCoreService.begun_since(db, now - DAY, now)
    listed = [span for of_check in known.by_check.values() for span in of_check]
    await OutageCoreService.find_starts(db, known, listed, now)

    for check in checks:
        assert [
            (span.started_at, span.ended_at)
            for span in known.by_check.get(check.id, [])
        ] == [
            (each.whole.failed[0], each.ended_at)
            for each in _seen(whole[check.id], now - DAY)
        ]


async def _of_every_age(
    db: AsyncSession, rng: random.Random, now: datetime, *, changed: bool = False
) -> dict[UUID, list[Down]]:
    """Checks of each mode, flapping lately or down for up to eighty days at one to three
    agents, some never up: the outages of each. When `changed`, agents were given a
    replicate check late, and another may have been replicate until some time ago."""
    agents, checks = await _checks(
        db, [(mode, rng.choice(INTERVALS)) for mode in AssignmentMode for _ in range(5)]
    )
    whole = {}
    for place, check in enumerate(checks):
        ran: dict[datetime, Ran] = {}
        if place % 5 < 2:
            edge = now - rng.choice([24, 72, 168, 330]) * HOUR
            ran = {one.at: one for one in _history(rng, check, agents, edge, now)}
        else:
            check.interval_seconds = 7200
            first = now - rng.uniform(1.5, 80) * DAY
            start = first - rng.choice([0, 0, 3]) * DAY
            replicate = check.assignment_mode == REPLICATE
            beside = rng.choice([1, 2, 3]) if replicate or changed else 1
            for n, agent in enumerate(agents[:beside]):
                at, down_from = (
                    start + 7 * n * MINUTE,
                    first + n * rng.uniform(0, 5) * DAY,
                )
                until = now
                if changed and n and replicate and rng.random() < 0.7:
                    at += rng.uniform(0, 1) * (now - at)
                elif changed and n and not replicate:
                    until = now - rng.uniform(0, 1) * (now - start)
                    down_from = first + n * rng.uniform(5, 80) * DAY
                while at < until:
                    up = (at < down_from) is not (rng.random() < 0.003)
                    ran.setdefault(at, Ran(at, up, agent))
                    at += 2 * HOUR
        check.created_at = now - 100 * DAY
        await _store(db, check, list(ran.values()))
        whole[check.id] = _outages(check, list(ran.values()), now)
    for agent in agents:
        agent.created_at = now - 100 * DAY
    await db.flush()
    return whole


@pytest.mark.parametrize("kept_days", [None, 30])
@pytest.mark.parametrize("cut", [0.0, 0.3, 0.7])
@pytest.mark.parametrize("seed", range(8))
async def test_a_start_said_to_be_known_is_the_first_failure_there_was(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    seed: int,
    cut: float,
    kept_days: int | None,
) -> None:
    """Whichever statements are cut off, and whatever results are no longer kept."""
    rng = random.Random(9000 + seed)
    now = utc_now()
    whole = await _of_every_age(db, rng, now)
    if kept_days:
        await keep_results_for(db, kept_days)
    read = LongReadCRUD.in_its_time

    async def cut_at_times(session: AsyncSession, reading: Any) -> Any:
        return None if rng.random() < cut else await read(session, reading)

    monkeypatch.setattr(LongReadCRUD, "in_its_time", cut_at_times)
    said = await InsightCoreService.what_happened(
        db, UserRole.VIEWER, rng.choice([24, 72, 168]), limit=5000
    )

    assert said.outages
    for each in said.outages:
        of_check = [
            down
            for down in whole[each.check_id]
            if down.failed[0] <= each.started_at
            and (down.until is None or each.started_at <= down.until)
        ]
        assert of_check, each
        if each.start_known:
            assert each.started_at == of_check[-1].failed[0], each
        if said.counted_all:
            assert each.ended_at == of_check[-1].ended_at, each


async def _stored(db: AsyncSession, agents: dict[UUID, Agent]) -> dict[UUID, list[Ran]]:
    """Every result there is of each check, oldest first."""
    ran = defaultdict(list)
    for row in await db.execute(
        text(
            "SELECT check_id, agent_id, timestamp, success FROM check_results "
            "ORDER BY timestamp"
        )
    ):
        ran[row.check_id].append(Ran(row.timestamp, row.success, agents[row.agent_id]))
    return ran


def _ended_before(
    check: Check, down: Down, kept: Sequence[Ran], oldest: datetime
) -> bool:
    """Whether a success since `oldest` would have ended `down`, had it been going on
    before the first failure kept of it: one of the agent it began at, or, for a check
    that has one place, of one that took no turns with that agent since its last result
    before (`_beside`), or since `oldest`."""
    first = next(each for each in kept if each.at == down.failed[0])
    own = [each for each in kept if each.agent.id == first.agent.id]
    before = [each for each in own if each.at < first.at]
    if any(each.passed for each in before):
        return True
    if check.assignment_mode == REPLICATE:
        return False
    starts = [each.at for each in before][-3:] or [oldest]
    after = [each.at for each in own if each.at >= first.at][:3]
    asked = len(starts) - 1
    others: dict[UUID, list[Ran]] = defaultdict(list)
    for each in kept:
        if each.agent.id != first.agent.id:
            others[each.agent.id].append(each)
    for ran in others.values():
        turns = [
            [each for each in ran if since < each.at < upto]
            for since, upto in pairwise([*starts, *after])
        ]
        in_turn = 1 <= len(turns[asked]) <= 3 and (
            sum(1 <= len(each) <= 3 for each in turns) >= 3
        )
        if not in_turn and any(each.passed for each in turns[asked]):
            return True
    return False


def _start_known(
    check: Check, down: Down, kept: Sequence[Ran], oldest: datetime
) -> bool:
    """Whether the first failure kept of an outage is known to be its first: by a
    success before it (`_ended_before`), or since there was nothing to keep, of a check
    or agent made after `oldest` or that had not run for forty days."""
    first = next(each for each in kept if each.at == down.failed[0])
    new = check.created_at >= oldest or (
        check.assignment_mode == REPLICATE
        and oldest <= first.agent.created_at <= first.at
    )
    return (
        new or first.at - oldest > 40 * DAY or _ended_before(check, down, kept, oldest)
    )


type Given = dict[UUID, list[tuple[datetime, str]]]
"""The failure each acknowledgement names, and who gave it, by check."""


def _on_it(
    check: Check,
    outages: Sequence[Down],
    down: Down,
    kept: Sequence[Ran],
    oldest: datetime,
    given: Given,
) -> list[tuple[datetime, str]]:
    """Those that belong to `down`, one of the check's `outages` that are kept, the one
    that is shown first: each that names a failure within it. One from before `oldest`
    may be of the first outage kept, unless a success since would have ended that."""
    held = [
        each
        for each in sorted(given[check.id])
        if down.failed[0] <= each[0] and (down.until is None or each[0] <= down.until)
    ]
    if down is outages[0] and not _ended_before(check, down, kept, oldest):
        held += sorted(
            (each for each in given[check.id] if each[0] < oldest), reverse=True
        )
    return held


def _held_unseen(ran: Sequence[Ran], oldest: datetime, start: datetime) -> bool:
    """Whether an agent of a replicate check was failing as the results kept begin, and
    ran it next after `start`: nothing kept says that it held an outage open until then.

    `test_every_list_says_one_thing_of_an_outage` leaves that case out: such a
    start is said to be known, by the success another agent had before it, and is not
    the first. It takes an agent that is silent for just the first runs after the oldest
    result kept, and another that begins to fail within them."""
    for agent in {each.agent.id for each in ran}:
        own = [each for each in ran if each.agent.id == agent]
        before = [each for each in own if each.at < oldest]
        since = any(oldest <= each.at <= start for each in own)
        if before and not before[-1].passed and not since:
            return True
    return False


async def _taken_on(
    db: AsyncSession, rng: random.Random, whole: dict[UUID, list[Down]]
) -> Given:
    """Somebody on every other outage there was, since one of its failures."""
    given: Given = defaultdict(list)
    for check_id, outages in whole.items():
        for down in outages:
            if rng.random() < 0.5:
                failed_at, who = rng.choice(down.failed), f"on {down.failed[0]}"
                given[check_id].append((failed_at, who))
                db.add(
                    OutageAcknowledgement(
                        check_id=check_id,
                        failed_at=failed_at,
                        acknowledged_at=failed_at,
                        acknowledged_by=who,
                    )
                )
    await db.flush()
    return given


def _no_longer_told(
    check: Check, ran: Sequence[Ran], kept: Sequence[Ran], oldest: datetime, down: Down
) -> bool:
    """Whether a success taken for the end of what came before ended nothing, which only
    results that are dropped say: its agent took turns with the failing one then."""
    if check.assignment_mode == REPLICATE:
        return _held_unseen(ran, oldest, down.failed[0])
    return _ended_before(check, down, kept, oldest) and any(
        oldest <= at < down.failed[0] for at in _beside(ran)
    )


@pytest.mark.parametrize("kept_days", [None, 30, 7])
@pytest.mark.parametrize("seed", range(16))
async def test_every_list_says_one_thing_of_an_outage(
    db: AsyncSession, seed: int, kept_days: int | None
) -> None:
    """Over a day, seven and thirty, however long results are kept: its first failure
    that is, whether that is known to be the first there was, and who is on it, as they
    say so and take it back."""
    rng = random.Random(77_000 + seed)
    now = utc_now()
    whole = await _of_every_age(db, rng, now, changed=True)
    checks = {check.id: check for check in await db.scalars(select(Check))}
    agents = {agent.id: agent for agent in await db.scalars(select(Agent))}
    every = await _stored(db, agents)
    # Some were made just before their first result.
    for check in checks.values():
        if rng.random() < 0.4:
            check.created_at = every[check.id][0].at
    for agent in agents.values():
        ran = [
            r.at for of_check in every.values() for r in of_check if r.agent is agent
        ]
        if ran and rng.random() < 0.3:
            agent.created_at = min(ran)
    given = await _taken_on(db, rng, whole)
    if kept_days:
        await keep_results_for(db, kept_days)
    kept = await _stored(db, agents)
    oldest = await AggregateRefreshCoreService.results_known_from(db)
    outages = {
        check_id: _outages(check, kept[check_id], now)
        for check_id, check in checks.items()
    }

    async def all_lists_say_so() -> Counter[bool]:
        said = Counter[bool]()
        for days in (1, 7, 30):
            happened = await InsightCoreService.what_happened(
                db, UserRole.VIEWER, days * 24, limit=5000
            )
            assert happened.counted_all
            told = defaultdict(list)
            for each in happened.outages:
                who = each.acknowledgement and each.acknowledgement.acknowledged_by
                told[each.check_id].append((each.started_at, each.start_known, who))
                said[each.start_known] += 1
            for check_id, check in checks.items():
                of_check = outages[check_id]
                ran = kept[check_id]
                on_it = {
                    down.failed[0]: _on_it(check, of_check, down, ran, oldest, given)
                    for down in of_check
                }
                assert sorted(told[check_id]) == [
                    (
                        down.failed[0],
                        _start_known(check, down, ran, oldest),
                        on_it[down.failed[0]][0][1] if on_it[down.failed[0]] else None,
                    )
                    for down in of_check
                    if down.failed[-1] >= happened.since
                ], f"{days} d, {check.assignment_mode}"
        return said

    said = await all_lists_say_so()
    assert said[True]
    assert said[False] or kept_days is None
    for check_id, check in checks.items():
        first = {down.failed[0] for down in whole[check_id]}
        for down in outages[check_id]:
            assert (
                not _start_known(check, down, kept[check_id], oldest)
                or down.failed[0] in first
                or _no_longer_told(check, every[check_id], kept[check_id], oldest, down)
            ), check.assignment_mode

    changed = 0
    for check_id, check in checks.items():
        if not outages[check_id] or rng.random() < 0.3:
            continue
        newest = outages[check_id][-1]
        on_it = _on_it(check, outages[check_id], newest, kept[check_id], oldest, given)
        asked = (db, "ada", check_id, newest.failed[0])
        try:
            if rng.random() < 0.5:
                await OutageAcknowledgementCoreService.withdraw(*asked)
                given[check_id] = [e for e in given[check_id] if e not in on_it]
            else:
                await OutageAcknowledgementCoreService.acknowledge(*asked)
                if not on_it:
                    given[check_id].append((newest.failed[-1], "ada"))
        except OutageNotOngoingException:
            continue
        changed += 1
    assert changed
    left = await db.scalar(select(func.count()).select_from(OutageAcknowledgement))
    assert left == sum(map(len, given.values()))
    await all_lists_say_so()


@pytest.mark.parametrize("seed", range(12))
async def test_with_too_many_to_read_those_since_a_moment_are_all_there(
    db: AsyncSession, seed: int
) -> None:
    """Whatever had not ended by then is there too: known to have begun earlier, or
    dated from its first failure after that."""
    rng = random.Random(seed)
    now = utc_now()
    since = now - rng.choice([24, 72, 168]) * HOUR
    agents, checks = await _checks(
        db, [(mode, rng.choice(INTERVALS)) for mode in AssignmentMode for _ in range(6)]
    )
    ran = {check.id: _history(rng, check, agents, since, now) for check in checks}
    # One that was down from before all of them until a few minutes ago.
    ran[checks[0].id] = [
        Ran(now - n * MINUTE, n < 5 or n > 9000, agents[0]) for n in range(0, 9010, 10)
    ]
    for check in checks:
        await _store(db, check, ran[check.id])

    known = await OutageCoreService.begun_since(
        db, since, now, limit=rng.choice([5, 40])
    )

    from_then = known.known_since
    assert since < from_then < now
    for check in checks:
        truth = [
            each
            for each in _truth(check, ran[check.id], since, now)
            if each.last_failed_at > from_then
        ]
        of_check = [
            span
            for span in known.by_check.get(check.id, [])
            if span.last_failed_at > from_then
        ]
        assert [(each.last_failed_at, each.ended_at) for each in of_check] == [
            (each.last_failed_at, each.ended_at) for each in truth
        ]
        for span, down in zip(of_check, truth, strict=True):
            if down.started_at > from_then:
                assert span.started_at == down.started_at
            else:
                assert span.began_earlier or span.started_at == min(
                    each.at
                    for each in ran[check.id]
                    if not each.passed and each.at > from_then
                )


@pytest.mark.parametrize("mode", [AssignmentMode.MANUAL, REPLICATE])
async def test_an_hour_up_between_two_outages_is_not_part_of_one(
    db: AsyncSession, mode: AssignmentMode
) -> None:
    """Every half an hour: down for five hours, up for one, down for five."""
    agents, (check,) = await _checks(db, [(mode, 1800)])
    first = utc_now().replace(minute=1, second=0, microsecond=0) - 12 * HOUR
    await _store(
        db,
        check,
        [
            Ran(first + 30 * n * MINUTE, n in (10, 11) or not 0 <= n < 22, agents[0])
            for n in range(-2, 24)
        ],
    )
    async with admin_api(db) as api:
        said = await api.get("checks/outages")
    assert [each["duration_seconds"] for each in said["outages"]] == [5 * 3600] * 2


@pytest.mark.parametrize("asked", [25.5, 30])
async def test_a_moved_check_reads_the_same_whenever_it_is_asked(
    db: AsyncSession, asked: float
) -> None:
    """It failed at one agent, passed at another and failed at the first again: two
    outages, wherever the parts a window is read in meet."""
    (one, other, _), (check,) = await _checks(db, [(AssignmentMode.MANUAL, 3600)])
    first = utc_now() - 40 * HOUR
    runs = [(True, one), (False, one), (True, other), (False, one), (True, one)]
    ran = [
        Ran(first + hour * HOUR, passed, agent)
        for hour, (passed, agent) in enumerate(runs, start=-1)
    ]
    await _store(db, check, ran)
    now = first + asked * HOUR
    known = await OutageCoreService.begun_since(db, now - 48 * HOUR, now)
    assert _told(known.by_check[check.id]) == _told(
        _truth(check, ran, now - 48 * HOUR, now)
    )
    assert len(known.by_check[check.id]) == 2


@pytest.mark.parametrize("mode", [AssignmentMode.MANUAL, AssignmentMode.DISTRIBUTE])
@pytest.mark.parametrize(
    ("back", "now_every"),
    [(120, 60), (60, 60), (60, 1440)],
    ids=["two_intervals", "within_one", "interval_raised_since"],
)
async def test_a_check_that_passed_elsewhere_and_came_back(
    db: AsyncSession, back: int, now_every: int, mode: AssignmentMode
) -> None:
    """Hourly then: it failed at one agent, moved to another that ran it at once and
    passed, moved back and failed at the first."""
    (one, other, _), (check,) = await _checks(db, [(mode, now_every * 60)])
    now = utc_now()
    last = now - 10 * MINUTE
    ran = [
        Ran(last - (back + 120) * MINUTE, True, one),
        Ran(last - (back + 60) * MINUTE, False, one),
        Ran(last - back * MINUTE, False, one),
        Ran(last - (back - 10) * MINUTE, True, other),
        Ran(last, False, one),
        Ran(last + 5 * MINUTE, True, one),
    ]
    await _store(db, check, ran)
    known = await OutageCoreService.begun_since(db, now - DAY, now)
    assert [span.failures for span in known.by_check[check.id]] == [1, 2]


@pytest.mark.parametrize("now_every", [60, 600, 7200])
@pytest.mark.parametrize("apart", [30.0, 0.5], ids=["turn_about", "at_one_time"])
async def test_an_agent_that_ran_beside_another_ends_nothing_of_its(
    db: AsyncSession, now_every: int, apart: float
) -> None:
    """A check two agents ran every ten minutes, down at one of them for three days, is
    now run by one: whatever its interval has been set to since, and wherever the parts
    a week is read in meet, that was one outage."""
    (one, other, _), (check,) = await _checks(db, [(AssignmentMode.MANUAL, now_every)])
    rng = random.Random(now_every)
    now = utc_now()
    ran = []
    for n in range(3, 150 * 6):
        at = now - 10 * n * MINUTE
        ran.append(Ran(at + rng.random() * timedelta(seconds=1), True, other))
        down = 6 * 6 <= n < 78 * 6
        ran.append(Ran(at - rng.random() * timedelta(seconds=2 * apart), not down, one))
    await _store(db, check, ran)
    known = await OutageCoreService.begun_since(db, now - 7 * DAY, now)
    assert [span.failures for span in known.by_check[check.id]] == [72 * 6]


async def test_a_start_is_found_in_few_statements_however_many_failed_then(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Down for twelve days, at one agent of late and at all three before, with more
    failures in some days than one statement gives: each is read again in shorter parts,
    never run by run."""
    monkeypatch.setattr(outage_history_crud, "MAX_PIECES", 100)
    agents, (check,) = await _checks(db, [(REPLICATE, 600)])
    now = utc_now()
    ran = [
        Ran(now - 10 * n * MINUTE - place * SECOND, n > 12 * 144, agent)
        for place, agent in enumerate(agents)
        for n in range(1 + 144 * 2 * bool(place), 13 * 144)
    ]
    await _store(db, check, ran)
    known = await OutageCoreService.begun_since(db, now - DAY, now)
    (span,) = known.by_check[check.id]
    read = AsyncMock(wraps=OutageHistoryCRUD.failure_runs)
    monkeypatch.setattr(OutageHistoryCRUD, "failure_runs", read)
    assert await OutageCoreService.find_starts(db, known, [span], now) == []
    assert span.started_at == min(each.at for each in ran if not each.passed)
    assert read.await_count < 40


async def test_a_few_days_are_read_without_opening_the_old_ones(
    db: AsyncSession,
) -> None:
    """Asked of every failure, and of every day there is, it would take minutes where
    results are kept for months."""
    agents, (check,) = await _checks(db, [(AssignmentMode.MANUAL, 60)])
    now = utc_now()
    await _store(
        db, check, [Ran(now - days * DAY, days == 100, agents[0]) for days in (0, 100)]
    )
    (old,) = (
        await db.execute(
            text(
                "SELECT CAST(c AS text) FROM show_chunks("
                "'check_results', older_than => INTERVAL '90 days') c"
            )
        )
    ).scalars()
    asked = AsyncMock(spec=AsyncSession)
    asked.execute.return_value = MagicMock(**{"all.return_value": []})
    await OutageHistoryCRUD.failure_runs(asked, now - DAY, limit=10)
    statement, given = asked.execute.await_args.args
    explain = text(f"EXPLAIN {statement.text}").bindparams(
        bindparam("check_ids", type_=ARRAY(PG_UUID(as_uuid=True)))
    )
    plan = "\n".join((await db.execute(explain, given)).scalars())
    assert "_chunk" in plan
    assert old.rpartition(".")[2] not in plan
