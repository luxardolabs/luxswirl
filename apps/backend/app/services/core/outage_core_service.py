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
from app.models.enum_model import AssignmentMode, CheckHealthStatus, OutageState
from app.schemas.known_outages_schema import KnownOutages
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService

# The most runs of failures an answer about the last days is made from.
MAX_RUNS = 5_000
# How long before the window the start of an outage already going on is looked for.
_START_WITHIN = timedelta(days=7)
# The same for a check that stores a result less than once a day: it has few.
_SLOW_START_WITHIN = timedelta(days=365)
_DAY_SECONDS = 86_400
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
            )
            runs += read
            if not whole:
                known_since = min((run.last_failed_at for run in read), default=start)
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
        return KnownOutages(outage_spans(runs, checks, now, cut), known_since)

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
        since = now - _START_WITHIN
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
        await OutageCoreService.find_starts(db, [newest], since)
        return newest

    @staticmethod
    async def were_going_on(
        db: AsyncSession, asked: Sequence[tuple[OutageSpan, datetime]]
    ) -> list[bool | None]:
        """Whether each outage was going on at a moment before its known start: at one of
        its agents no success came between the two. None when no result of then is left
        to say. In the order asked."""
        of_agents = [
            (place, (span.check.id, agent_id, span.started_at))
            for place, (span, _) in enumerate(asked)
            # One not known to have begun earlier may only have no result before it.
            for agent_id in [agent_id for agent_id, _ in span.earlier] or [None]
        ]
        if not of_agents:
            return []
        starts = await OutageHistoryCRUD.first_failures(
            db, [begun for _, begun in of_agents], min(moment for _, moment in asked)
        )
        same: list[bool | None] = [False for _ in asked]
        for (place, _), (began, found) in zip(of_agents, starts, strict=True):
            if began <= asked[place][1]:
                same[place] = True
            elif not found:
                same[place] = same[place] or None
        return same

    @staticmethod
    async def find_starts(
        db: AsyncSession, listed: Sequence[OutageSpan], since: datetime
    ) -> list[OutageSpan]:
        """Date each listed outage that was already going on from its first failure, the
        earliest of its agents'. The ones found to begin before that is looked for."""
        asked = [
            (span, agent_id, failed_at)
            for span in listed
            for agent_id, failed_at in span.earlier
        ]
        older: dict[int, OutageSpan] = {}
        for within, slow in ((_START_WITHIN, False), (_SLOW_START_WITHIN, True)):
            some = [
                each
                for each in asked
                if ((each[0].check.interval_seconds or 0) > _DAY_SECONDS) is slow
            ]
            starts = await OutageHistoryCRUD.first_failures(
                db,
                [
                    (span.check.id, agent_id, failed_at)
                    for span, agent_id, failed_at in some
                ],
                since - within,
            )
            for (span, _, _), (began, found) in zip(some, starts, strict=True):
                span.started_at = min(span.started_at, began)
                if not found:
                    older[id(span)] = span
        return list(older.values())
