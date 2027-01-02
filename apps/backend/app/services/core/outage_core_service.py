"""
Outage core service - every check's outages, for whatever reads them.

What happened, which outages repeat, an uptime report and the acknowledgement of an
outage all take them from here, so none of them works one out another way. The database
gives each agent's runs of failures (`OutageHistoryCRUD`), and `app/core/outage_span.py`
puts them together.
"""

import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.liveness import silent_after
from app.core.outage_span import OutageSpan, going_on_before, outage_spans
from app.core.telemetry import spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.long_read_crud import LongReadCRUD
from app.crud.outage_history_crud import (
    LOOKS_BACK,
    AggregateRow,
    OutageHistoryCRUD,
)
from app.models.enum_model import AssignmentMode, CheckHealthStatus, OutageState
from app.schemas.known_outages_schema import KnownOutages
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.aggregate_refresh_core_service import (
    AggregateRefreshCoreService,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService

# The most runs of failures an answer about the last days is made from.
MAX_RUNS = 5_000
# How long ago an outage that goes on is looked for.
_GOING_ON_WITHIN = timedelta(days=7)
# How long ago the start of a listed outage is looked for, whatever it costs: a week
# before the longest list. Further back, as far as results are kept, for as long as the
# failures read for that are no more than so many. Both are counted from now, so that
# lists of one day and of seven find the same start.
_START_WITHIN = timedelta(days=14)
_FURTHER_FAILURES = 50_000
# The most runs of failures one statement gives for that: a few hundred checks are asked
# about, and each of their agents may have some.
_START_RUNS = 20_000
# While a statement finds fewer hours of failures than this, the next reads twice as
# much: the hours, since a check that stays down has one run however much is read.
_FEW_PIECES = 15_000
# The shortest part of any period worth reading again in place of one that held more than
# a statement gives, or took longer than one may.
_READ_LEAST = timedelta(hours=1)
# How long a statement is meant to take, in seconds: half of what one may (`LongReadCRUD.in_its_time`).
# A part of a period is made as long as that allows, by how long the last one took: what
# one costs goes by how many results there are, and by what else the database does.
_READ_SECONDS = 1.5
# How long a window is read for, in seconds, before what was read is all that is known;
# and how long the starts of listed outages, or last successes, are looked for before
# what is left is said not to be known.
WINDOW_SECONDS = 30
STARTS_SECONDS = 10
# How long one request reads outages for, all its readings together: a front gives it a
# minute, and the last statement begun and what else the request does need the rest.
REQUEST_SECONDS = 45
_NEXT = timedelta(microseconds=1)
# How much of a window the first statement reads, and any other at most: each reads up to
# twice as much as the one before it while it finds fewer than this many runs.
_READ_FIRST = timedelta(days=1)
_READ_AT_ONCE = timedelta(days=8)
_FEW_RUNS = 500
# How much is read first for the last success before a period, and at most: what costs is
# the failures since, and the results of old days are kept by check.
_LAST_UP_FIRST = timedelta(days=4)
_LAST_UP_AT_ONCE = timedelta(days=64)


def _next_part(part: timedelta, seconds: float, most: timedelta) -> timedelta:
    """How much to read after a part that took so long, at most twice as much."""
    pace = min(2.0, _READ_SECONDS / max(seconds, 0.001))
    return min(max(part * pace, _READ_LEAST), most)


class OutageCoreService:
    """Reads outages.

    A `stop` is the moment, on the clock of `time.monotonic`, after which no reading of
    a request begins another statement: each has a limit of its own too."""

    @staticmethod
    def stop_after(seconds: float, stop: float | None = None) -> float:
        """The moment so many seconds from now, or `stop` when that is sooner."""
        own = time.monotonic() + seconds
        return own if stop is None else min(own, stop)

    @staticmethod
    def seconds_left(stop: float) -> float:
        """How long it is until `stop`."""
        return max(0.0, stop - time.monotonic())

    @staticmethod
    @spanned()
    async def begun_since(
        db: AsyncSession,
        since: datetime,
        now: datetime,
        *,
        limit: int = MAX_RUNS,
        check_ids: Collection[UUID] | None = None,
        stop: float | None = None,
    ) -> KnownOutages:
        """The outages since `since` of each check, or each of `check_ids`, made from
        the `limit` runs of failures that failed last: when there are more, every outage
        that had not ended by `known_since` is there, one that then paused for a while
        dated from after it. The window is read in parts, so that each
        statement ends well inside its timeout however often checks fail; where even a
        short one does not, or all of them take too long, those since then are all that
        is known."""
        runs: list[AggregateRow] = []
        # One that went on from the part before is counted there, so that how many parts
        # a window is read in changes nothing.
        begun = 0
        known_since, until, stretch = since, None, _READ_FIRST
        stop = OutageCoreService.stop_after(WINDOW_SECONDS, stop)
        while until is None or until > since:
            if time.monotonic() >= stop:
                known_since = (until or now) - _NEXT
                break
            start = max(since, (until or now) - stretch)
            began = time.monotonic()
            # n-plus-one: a part of the window each, a day of it at the least as a rule
            part = await OutageCoreService._read_part(
                db,
                start,
                until,
                limit=limit - begun,
                check_ids=check_ids,
                others={run.check_id for run in runs} if start == since else None,
            )
            if part is None:
                stretch = (until or now) - start
                if stretch <= _READ_LEAST:
                    known_since = (until or now) - _NEXT
                    break
                stretch = max(stretch / 4, _READ_LEAST)
                continue
            read, whole = part
            runs += read
            begun += sum(
                run.started_at is not None and run.failed_before is None for run in read
            )
            if not whole:
                known_since = min(
                    (run.last_failed_at for run in read if run.started_at),
                    default=start,
                )
                break
            until = start
            pace = _next_part(stretch, time.monotonic() - began, _READ_AT_ONCE)
            stretch = pace if len(read) < _FEW_RUNS else min(pace, stretch)
        checks = {
            check.id: check
            for check in await CheckCoreService.get_checks_by_ids(
                db, list({run.check_id for run in runs})
            )
        }
        cut = known_since if known_since > since else None
        return KnownOutages(
            outage_spans(runs, checks, now, since, cut),
            known_since,
            *OutageCoreService._whole_runs(runs, known_since, cut),
        )

    @staticmethod
    @spanned()
    async def _read_part(
        db: AsyncSession,
        start: datetime,
        until: datetime | None,
        *,
        limit: int,
        check_ids: Collection[UUID] | None,
        others: Collection[UUID] | None,
    ) -> tuple[list[AggregateRow], bool] | None:
        """`OutageHistoryCRUD.failure_runs` of a part of a period; None when it was cut
        off."""
        return await LongReadCRUD.in_its_time(
            db,
            lambda: OutageHistoryCRUD.failure_runs(
                db,
                start,
                limit=limit,
                check_ids=check_ids,
                start=start,
                until=until,
                others=others,
            ),
        )

    @staticmethod
    def _whole_runs(
        runs: Sequence[AggregateRow], since: datetime, cut: datetime | None
    ) -> tuple[list[AggregateRow], datetime]:
        """The runs with a failure from a moment on, and that moment: `since`, or right
        after `cut`, at which the oldest of those read failed last."""
        if cut is None:
            return list(runs), since
        return [run for run in runs if run.last_failed_at > cut], cut + _NEXT

    @staticmethod
    @spanned()
    async def down_since_before(
        db: AsyncSession,
        spans: Mapping[UUID, list[OutageSpan]],
        since: datetime,
        now: datetime,
    ) -> dict[UUID, list[OutageSpan]]:
        """The outages, `spans` taken in, of the checks down now by a failure from before
        the window: ones that run less often than it is long. Each is known by its last
        failure alone. Of a replicate check, any of its agents may be the one."""
        down, _ = await CheckCoreService.list_checks_with_health(
            db,
            enabled_only=True,
            status=CheckHealthStatus.DOWN,
            with_heartbeats=True,
            limit=MAX_RUNS,
        )
        checks = {check.id: check for check, _, _, _ in down}
        replicated = {
            check.id
            for check in checks.values()
            if check.assignment_mode == AssignmentMode.REPLICATE
        }
        current = await CheckResultCoreService.get_current_results_batch(
            db, [each for each in checks if each not in replicated | spans.keys()]
        )
        failing: list[tuple[UUID, UUID | None, datetime]] = [
            (check_id, None, row.timestamp) for check_id, row in current.items()
        ]
        if replicated:
            placement = await AgentAssignmentCoreService.placement(db, replicated)
            failing += [
                (check_id, agent_id, failed_at)
                for check_id, agent_id, failed_at in await OutageHistoryCRUD.left_failing(
                    db,
                    [
                        (check_id, agent_id, now - silent_after(interval))
                        for check_id, agents in placement.items()
                        for interval in [checks[check_id].interval_seconds]
                        for agent_id in agents
                    ],
                )
                if failed_at < since or check_id not in spans
            ]
        found: dict[UUID, list[OutageSpan]] = {}
        for check_id, agent_id, failed_at in failing:
            found[check_id] = going_on_before(
                checks[check_id],
                agent_id,
                failed_at,
                found.get(check_id) or spans.get(check_id, []),
            )
        return found

    @staticmethod
    @spanned(ids=("check_id",))
    async def going_on(
        db: AsyncSession, check_id: UUID, now: datetime, *, stop: float | None = None
    ) -> OutageSpan | None:
        """The outage the check is in now, dated from its start as far as that is looked
        for; None while it is up, or nothing says how it is."""
        since = now - _GOING_ON_WITHIN
        stop = OutageCoreService.stop_after(REQUEST_SECONDS, stop)
        known = await OutageCoreService.begun_since(
            db, since, now, check_ids=[check_id], stop=stop - STARTS_SECONDS
        )
        spans = known.by_check
        spans |= await OutageCoreService.down_since_before(db, spans, since, now)
        if not (of_check := spans.get(check_id)):
            return None
        newest = of_check[0]
        current = await CheckResultCoreService.get_current_results_batch(db, [check_id])
        row = current.get(check_id)
        up = None if row is None else bool(row.success)
        if newest.state(up) != OutageState.ONGOING:
            return None
        await OutageCoreService.find_starts(db, known, [newest], now, stop=stop)
        return newest

    @staticmethod
    @spanned()
    async def began_after(
        db: AsyncSession, asked: Sequence[tuple[OutageSpan, datetime]]
    ) -> list[bool]:
        """Whether each outage is known to have begun after a moment before the start it
        is dated from: what went on at that moment was another. In the order asked.

        Whether its start is known is another question. All results are kept since some
        time, so an outage read back to its first failure kept began after any moment
        since then. It began after an earlier one too when a success came before it, or
        another outage of the check: a failure kept that is not one of its own."""
        if not asked:
            return []
        oldest = await AggregateRefreshCoreService.results_known_from(db)
        later = [span.first_kept and moment >= oldest for span, moment in asked]
        # Nothing is kept from before `oldest`.
        left = [
            (place, span, max(moment, oldest))
            for place, (span, moment) in enumerate(asked)
            if not later[place]
        ]
        passed = await LongReadCRUD.in_its_time(
            db,
            lambda: OutageHistoryCRUD.passed_between(
                db,
                [
                    (span.check.id, span.begun_by, since, span.started_at)
                    for _, span, since in left
                ],
            ),
        )
        for (place, _, _), was_up in zip(left, passed or [], strict=False):
            later[place] = was_up
        left = [each for each in left if each[1].first_kept and not later[each[0]]]
        failed = await LongReadCRUD.in_its_time(
            db,
            lambda: OutageHistoryCRUD.failed_between(
                db, [(span.check.id, since, span.started_at) for _, span, since in left]
            ),
        )
        for (place, _, _), was_down in zip(left, failed or [], strict=False):
            later[place] = was_down
        return later

    @staticmethod
    @spanned()
    async def last_up(
        db: AsyncSession,
        check_ids: Collection[UUID],
        since: datetime,
        until: datetime,
        *,
        stop: float | None = None,
    ) -> tuple[dict[UUID, tuple[datetime, UUID]], set[UUID]]:
        """When each check last passed between the two times, and at which agent; and the
        ones that did not. One in neither could not be read in time.

        A part of the time is read after another, each for the checks not found yet."""
        found: dict[UUID, tuple[datetime, UUID]] = {}
        left, part = set(check_ids), _LAST_UP_FIRST
        stop = OutageCoreService.stop_after(STARTS_SECONDS, stop)
        while left and until > since:
            if time.monotonic() >= stop:
                return found, set()
            start = max(since, until - part)
            began = time.monotonic()
            # n-plus-one: a part of the time each, a few for all there is
            read = await LongReadCRUD.in_its_time(
                db,
                partial(OutageHistoryCRUD.last_successes, db, left, start, until=until),
            )
            if read is None:
                part = until - start
                if part <= _READ_LEAST:
                    return found, set()
                part = max(part / 4, _READ_LEAST)
                continue
            found |= read
            left -= read.keys()
            until = start
            part = _next_part(part, time.monotonic() - began, _LAST_UP_AT_ONCE)
        return found, left

    @staticmethod
    @spanned()
    async def _date_by_last_success(
        db: AsyncSession,
        spans: Sequence[OutageSpan],
        until: datetime,
        oldest: datetime,
        stop: float,
    ) -> tuple[list[OutageSpan], dict[int, bool]]:
        """Date the outages that were going on at `until` of checks that have one place
        from the last success before it, which costs little however long one lasts: the
        ones dated so, and whether each check passed before since `oldest`, before which
        no result is kept, by the outage's `id()`. The others have to be read back run by
        run (`OutageHistoryCRUD.failing_since` says when)."""
        of_check = Counter(span.check.id for span in spans)
        asked = {
            span.check.id: span
            for span in spans
            if span.check.assignment_mode != AssignmentMode.REPLICATE
            and of_check[span.check.id] == 1
        }
        found, never = await OutageCoreService.last_up(
            db, asked, oldest, until, stop=stop
        )
        since: list[tuple[UUID, UUID | None, datetime]] = [
            *((check_id, agent_id, at) for check_id, (at, agent_id) in found.items()),
            *((check_id, None, oldest - _NEXT) for check_id in never),
        ]
        if not since:
            return [], {}
        first = await LongReadCRUD.in_its_time(
            db, lambda: OutageHistoryCRUD.failing_since(db, since, until)
        )
        dated = []
        for check_id, failed_at in (first or {}).items():
            span = asked[check_id]
            if failed_at > span.started_at:
                continue
            span.started_at, span.first_kept = failed_at, True
            dated.append(span)
        return dated, {id(span): span.check.id in found for span in dated}

    @staticmethod
    @spanned()
    async def _judge_starts(
        db: AsyncSession,
        spans: Sequence[OutageSpan],
        oldest: datetime,
        passed: Mapping[int, bool],
        *,
        stop: float | None = None,
    ) -> tuple[list[OutageSpan], bool]:
        """Say of each outage dated from the first of its failures that are kept whether
        that was the first there was; and give those that may have begun before `oldest`,
        since when results are kept, and whether all could be judged. `passed` says of
        some, by `id()`, whether a success before it is kept. After `stop` nothing more
        is asked, and one that would have been is not known to be the first.

        A start is known when what came before it is: a success that would have ended the
        outage (`OutageHistoryCRUD.passed_between`), for a replicate check of the agent
        it began at; or nothing at all, since that check or agent was made after the
        oldest result kept, or ran nothing for as long as an outage goes on through a
        silence (`LOOKS_BACK`). No other place says so, and the period that is listed
        has no part in it."""
        # Whatever found the others looked back past such a silence.
        near = [span for span in spans if span.started_at - oldest <= LOOKS_BACK]
        if not near:
            return [], True
        asked = [span for span in near if id(span) not in passed]
        up = dict(passed)
        told: list[bool] | None = None if asked else []
        if asked and (stop is None or OutageCoreService.seconds_left(stop) > 0):
            told = await LongReadCRUD.in_its_time(
                db,
                lambda: OutageHistoryCRUD.passed_between(
                    db,
                    [
                        (span.check.id, span.begun_by, oldest, span.started_at)
                        for span in asked
                    ],
                ),
            )
        up |= dict(zip(map(id, asked), told or [], strict=False))
        unsure = [span for span in near if not up.get(id(span))]
        begun_by = {span.begun_by for span in unsure if span.begun_by is not None}
        made_at = {
            agent.id: agent.created_at
            for agent in await AgentCRUD.list_by_ids(db, begun_by)
        }
        for span in unsure:
            agent_made = made_at.get(span.begun_by) if span.begun_by else None
            span.may_be_older = span.check.created_at < oldest and (
                agent_made is None or not oldest <= agent_made <= span.started_at
            )
        return unsure, told is not None

    @staticmethod
    @spanned()
    async def judge_starts(
        db: AsyncSession, of_checks: Sequence[Sequence[OutageSpan]], stop: float
    ) -> datetime | None:
        """Say of these outages, as `begun_since` read them, whether their starts are
        known (`_judge_starts`), for an answer that lists none: all of a check's in each,
        newest first. None, or, when they could not all be judged in time, the moment
        since when all are.

        Asks about the first outage of a check that has one place, and of each agent a
        replicate check's began at: a success came before the later ones."""
        passed: dict[int, bool] = {}
        for of_check in of_checks:
            seen: set[UUID | None] = set()
            for span in reversed(of_check):
                if span.begun_by in seen:
                    passed[id(span)] = True
                seen.add(span.begun_by)
        unsure, judged = await OutageCoreService._judge_starts(
            db,
            [span for of_check in of_checks for span in of_check if span.first_kept],
            await AggregateRefreshCoreService.results_known_from(db),
            passed,
            stop=stop,
        )
        if judged:
            return None
        return max(
            (span.started_at + _NEXT for span in unsure if span.may_be_older),
            default=None,
        )

    @staticmethod
    @spanned()
    async def find_starts(
        db: AsyncSession,
        known: KnownOutages,
        listed: Sequence[OutageSpan],
        now: datetime,
        *,
        stop: float | None = None,
    ) -> list[tuple[OutageSpan, datetime]]:
        """Date each listed outage that was already going on from its first failure: from
        the last success before it where that says enough, else by reading on from
        where `known` begins, a part of the time before it after another. Then say of
        each whether its start is known (`_judge_starts`).

        Those that may have begun earlier still, each with the moment before which what
        is known of the check some other way may be about it: the start of one that began
        before as many results as are read for it, or as could be in time; else the
        oldest result kept, since the ones from then on told all there was."""
        if not listed:
            return []
        oldest = await AggregateRefreshCoreService.results_known_from(db)
        found = [span for span in listed if span.first_kept and not span.began_earlier]
        asked = [span for span in listed if span.began_earlier]
        stop = OutageCoreService.stop_after(STARTS_SECONDS, stop)
        dated, passed = await OutageCoreService._date_by_last_success(
            db, asked, known.runs_from, oldest, stop
        )
        found += dated
        asked = [span for span in asked if id(span) not in passed]
        left = {id(span): span for span in asked}
        runs, until = list(known.runs), known.runs_from
        always, stretch, further = now - _START_WITHIN, _READ_FIRST, 0
        while (
            left
            and until > oldest
            and (until > always or further < _FURTHER_FAILURES)
            and time.monotonic() < stop
        ):
            # The parts meet at `always`, wherever the first began.
            start = max(until - stretch, oldest, always if until > always else oldest)
            checks = {span.check.id: span.check for span in left.values()}
            began = time.monotonic()
            # n-plus-one: a part of the time before the window each
            part = await OutageCoreService._read_part(
                db, start, until, limit=_START_RUNS, check_ids=checks, others=checks
            )
            if part is None:
                stretch = until - start
                if stretch <= _READ_LEAST:
                    break
                stretch = max(stretch / 4, _READ_LEAST)
                continue
            read, whole = part
            if not whole and stretch > _READ_LEAST:
                # Going on from the oldest run read may be going on from a minute ago.
                stretch = max(stretch / 4, _READ_LEAST)
                continue
            if until <= always:
                further += sum(run.failures for run in read)
            cut = (
                None
                if whole
                else min(run.last_failed_at for run in read if run.started_at)
            )
            pace = _next_part(stretch, time.monotonic() - began, _READ_AT_ONCE)
            few = whole and (not read or read[0].pieces < _FEW_PIECES)
            stretch = pace if few else min(pace, stretch)
            read, until = OutageCoreService._whole_runs(read, start, cut)
            runs += read
            spans = outage_spans(runs, checks, now, start, cut)
            for each, span in list(left.items()):
                same = next(
                    (
                        one
                        for one in spans.get(span.check.id, [])
                        if one.started_at <= span.started_at
                    ),
                    None,
                )
                if same is None:
                    continue
                span.started_at, span.begun_by = same.started_at, same.begun_by
                span.first_kept = same.first_kept
                span.earlier = same.earlier or span.earlier
                if not same.began_earlier:
                    del left[each]
        found += [span for span in asked if id(span) not in left]
        unsure, _ = await OutageCoreService._judge_starts(
            db, found, oldest, passed, stop=stop
        )
        return [
            *((span, span.started_at) for span in left.values()),
            *((span, oldest) for span in unsure),
        ]
