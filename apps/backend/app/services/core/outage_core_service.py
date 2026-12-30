"""
Outage core service - every check's outages, for whatever reads them.

What happened, which outages repeat, an uptime report and the acknowledgement of an
outage all take them from here, so none of them works one out another way. The database
gives each agent's runs of failures (`OutageHistoryCRUD`), and `app/core/outage_span.py`
puts them together.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.liveness import silent_after
from app.core.outage_span import OutageSpan, going_on_before, outage_spans
from app.crud.outage_history_crud import AggregateRow, OutageHistoryCRUD
from app.crud.timescale_crud import TimescaleCRUD
from app.models.enum_model import AssignmentMode, CheckHealthStatus, OutageState
from app.schemas.known_outages_schema import KnownOutages
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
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
# The shortest part of that time worth reading again in place of one that held more than
# a statement gives.
_READ_LEAST = timedelta(hours=1)
_NEXT = timedelta(microseconds=1)
# How much of a window the first statement reads, and any other at most: each reads
# twice as much as the one before it while it finds fewer than this many runs.
_READ_FIRST = timedelta(days=1)
_READ_AT_ONCE = timedelta(days=8)
_FEW_RUNS = 500


class OutageCoreService:
    """Reads outages."""

    @staticmethod
    async def begun_since(
        db: AsyncSession,
        since: datetime,
        now: datetime,
        *,
        limit: int = MAX_RUNS,
        check_ids: Collection[UUID] | None = None,
    ) -> KnownOutages:
        """The outages since `since` of each check, or each of `check_ids`, made from
        the `limit` runs of failures that failed last: when there are more, every outage
        that had not ended by `known_since` is there, one that then paused for a while
        dated from after it. The window is read in parts, so that each
        statement ends well inside its timeout however often checks fail."""
        runs: list[AggregateRow] = []
        known_since, until, stretch = since, None, _READ_FIRST
        while until is None or until > since:
            start = max(since, (until or now) - stretch)
            read, whole = await OutageHistoryCRUD.failure_runs(
                db,
                since,
                limit=limit - len(runs),
                check_ids=check_ids,
                start=start,
                until=until,
                others={run.check_id for run in runs} if start == since else None,
            )
            runs += read
            if not whole:
                known_since = min(
                    (run.last_failed_at for run in read if run.started_at),
                    default=start,
                )
                break
            until = start
            if len(read) < _FEW_RUNS:
                stretch = min(2 * stretch, _READ_AT_ONCE)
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
    def _whole_runs(
        runs: Sequence[AggregateRow], since: datetime, cut: datetime | None
    ) -> tuple[list[AggregateRow], datetime]:
        """The runs with a failure from a moment on, and that moment: `since`, or right
        after `cut`, at which the oldest of those read failed last."""
        if cut is None:
            return list(runs), since
        return [run for run in runs if run.last_failed_at > cut], cut + _NEXT

    @staticmethod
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
    async def going_on(
        db: AsyncSession, check_id: UUID, now: datetime
    ) -> OutageSpan | None:
        """The outage the check is in now, dated from its start as far as that is looked
        for; None while it is up, or nothing says how it is."""
        since = now - _GOING_ON_WITHIN
        known = await OutageCoreService.begun_since(
            db, since, now, check_ids=[check_id]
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
        await OutageCoreService.find_starts(db, known, [newest], now)
        return newest

    @staticmethod
    async def began_after(
        db: AsyncSession, asked: Sequence[tuple[OutageSpan, datetime]]
    ) -> list[bool]:
        """Whether each outage is known to have begun after a moment before the start it
        is dated from: what went on at that moment was another. It is not where no
        result of then is kept. In the order asked."""
        told = await OutageHistoryCRUD.passed_between(
            db,
            [
                (span.check.id, span.begun_by, moment, span.started_at)
                for span, moment in asked
            ],
        )
        return [
            passed or (span.dated and kept)
            for (span, _), (passed, kept) in zip(asked, told, strict=True)
        ]

    @staticmethod
    async def find_starts(
        db: AsyncSession,
        known: KnownOutages,
        listed: Sequence[OutageSpan],
        now: datetime,
    ) -> list[OutageSpan]:
        """Date each listed outage that was already going on from its first failure, by
        reading on from where `known` begins, a part of the time before it after
        another. The ones whose start that does not say: they began before the results
        that are kept, or before as many as are read for it."""
        asked = [span for span in listed if span.began_earlier]
        oldest = await TimescaleCRUD.get_oldest_results_chunk_start(db)
        if not asked or oldest is None:
            return asked
        left = {id(span): span for span in asked}
        runs, until = list(known.runs), known.runs_from
        always, stretch, further = now - _START_WITHIN, _READ_FIRST, 0
        while (
            left and until > oldest and (until > always or further < _FURTHER_FAILURES)
        ):
            # The parts meet at `always`, wherever the first began.
            start = max(until - stretch, oldest, always if until > always else oldest)
            checks = {span.check.id: span.check for span in left.values()}
            read, whole = await OutageHistoryCRUD.failure_runs(
                db,
                start,
                limit=_START_RUNS,
                check_ids=checks,
                until=until,
                others=checks,
            )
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
            if whole and (not read or read[0].pieces < _FEW_PIECES):
                stretch = min(2 * stretch, _READ_AT_ONCE)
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
                span.dated = same.dated
                span.earlier = same.earlier or span.earlier
                if not same.began_earlier:
                    del left[each]
        found = [span for span in asked if id(span) not in left]
        told = await OutageHistoryCRUD.passed_between(
            db,
            [(span.check.id, span.begun_by, oldest, span.started_at) for span in found],
        )
        return [
            *left.values(),
            # With no success before it, it may only have no result from before.
            *(
                span
                for span, (passed, _) in zip(found, told, strict=True)
                if not passed
            ),
        ]
