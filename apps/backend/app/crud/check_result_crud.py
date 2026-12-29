"""
CheckResult CRUD - database queries for check result operations.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    Numeric,
    Row,
    Select,
    Subquery,
    and_,
    any_,
    case,
    cast,
    column,
    desc,
    func,
    literal,
    not_,
    or_,
    select,
    table,
    text,
    true,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql import ColumnElement

from app.core.check_placement import Placement
from app.core.clock_lead import CLOCK_LAG_MARGIN
from app.core.datetime_utils import utc_now
from app.core.history_window import MAX_POINTS, bucket_width
from app.crud._check_health import (
    agent_reporting,
    current_result,
    health_condition,
    silent_after_seconds,
)
from app.crud._check_search import ids_matching_search, ids_with_text, search_text
from app.models.agent_model import Agent
from app.models.check_artifact_model import CheckArtifact
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import (
    AgentApprovalStatus,
    AssignmentMode,
    CheckHealthStatus,
)
from app.models.latest_pass_artifact_model import LatestPassArtifact
from app.schemas.check_result_schema import KeptAnswer
from app.schemas.check_schema import SearchText


def _in_use() -> ColumnElement[bool]:
    """The checks the dashboard lists: all but those pinned to an archived agent.

    A check pinned to an archived agent is out of use with it. A replicated or
    distributed check runs on its pool, whatever its placeholder agent, so it
    stays. For a query that joins Agent on Check.agent_id.
    """
    return or_(
        Check.assignment_mode != AssignmentMode.MANUAL,
        Agent.approval_status != AgentApprovalStatus.ARCHIVED,
    )


def _drawn_results(check_ids: list[UUID], minutes: int) -> Subquery:
    """The checks' results of the last `minutes`, each as a status bar reads it,
    with `timestamp` when it ran by the server's clock.

    A slow clock stamps its results old: each of its agent's is moved on by the
    agent's recorded lag (`clock_behind_seconds`), those stamped before the window
    among them. One the lag would move past now was stamped before the clock fell
    behind, and stays where it is.
    """
    now = literal(utc_now(), DateTime(timezone=True))
    cutoff = now - timedelta(minutes=minutes)
    # The recorded lag is true to within this margin.
    latest = now + CLOCK_LAG_MARGIN
    lag = func.make_interval(0, 0, 0, 0, 0, 0, Agent.clock_behind_seconds)
    # One array, not one parameter an id: a statement takes 32,767.
    of_checks = CheckResult.check_id == any_(
        cast(check_ids, ARRAY(PG_UUID(as_uuid=True)))
    )
    stamped = CheckResult.timestamp
    read = (CheckResult.success, CheckResult.latency_ms, CheckResult.http_status_code)
    in_window = (
        select(
            CheckResult.check_id,
            case((stamped + lag <= latest, stamped + lag), else_=stamped).label(
                "timestamp"
            ),
            *read,
        )
        .join(Agent, Agent.id == CheckResult.agent_id)
        .where(of_checks, stamped >= cutoff)
    )
    # Read agent by agent (the OFFSET keeps it a probe of its own): only an agent
    # with a slow clock is read past the window, and only as far as its lag.
    earlier = (
        select(CheckResult.check_id, (stamped + lag).label("timestamp"), *read)
        .where(
            CheckResult.agent_id == Agent.id,
            of_checks,
            stamped >= cutoff - lag,
            stamped < func.least(cutoff, latest - lag),
        )
        .offset(0)
        .correlate(Agent)
        .lateral("earlier")
    )
    return union_all(
        in_window,
        select(*earlier.c)
        .select_from(Agent)
        .join(earlier, true())
        .where(Agent.clock_behind_seconds > 0),
    ).subquery("drawn")


# A row of labelled aggregates (count/sum/avg/percentile over results): SQLAlchemy
# 2.1 cannot type `func.*` columns, so the row is typed by its arity only.
type AggregateRow = Row[*tuple[Any, ...]]

# A `"nameserver"` key's string value in stored metrics, captured as the JSON
# string it is written as, quotes and escapes included. Rows stored before the
# server wrote compact JSON have a space after the colon.
_NAMESERVER_VALUE = r'"nameserver"\s*:\s*("(?:[^"\\]|\\.)*")'


class ResultCounts(NamedTuple):
    """How many results a check reported in a window, and how many succeeded."""

    total: int
    successful: int


# Per check, per window (hours back from now).
type UptimeCounts = dict[UUID, dict[int, ResultCounts]]

# The hourly continuous aggregate `init_timescale` creates (app/db/database.py): a
# row per check and hour, materialized only, refreshed every hour up to an hour ago.
_HOURLY = table(
    "check_results_hourly",
    column("check_id", PG_UUID(as_uuid=True)),
    column("bucket", DateTime(timezone=True)),
    column("check_count", Integer),
    column("success_rate", Float),
)
_HOUR = timedelta(hours=1)
# How old an hour must be before its aggregate row is read: the policy's one-hour
# end offset plus up to an hour between runs.
_SETTLED = timedelta(hours=2)


def _next_hour(moment: datetime) -> datetime:
    """`moment` rounded up to the hour (itself when it is on one)."""
    floor = moment.replace(minute=0, second=0, microsecond=0)
    return floor if floor == moment else floor + _HOUR


class CheckResultCRUD:
    """Database queries for check results."""

    @staticmethod
    async def bulk_insert_idempotent(
        db: AsyncSession, rows: list[dict[str, Any]]
    ) -> list[CheckResult]:
        """Bulk-insert check results idempotently.

        ON CONFLICT DO NOTHING on either unique index: an agent retry (same check,
        same instant) is a no-op at the DB level, and so is a row whose id another
        report took for another check at the same instant while this one ran.
        Returns only the rows actually inserted — skipped duplicates are not
        returned, so the caller never re-processes them.

        Inserted in chunks so a single statement's bind-parameter count
        (rows × columns) stays under Postgres/asyncpg's hard cap of 32767 — a
        large agent batch (default report_batch_size=5000) otherwise overflows it.
        """
        if not rows:
            return []
        # Each row contributes (columns) bind params; a single statement must stay
        # under Postgres/asyncpg's 32767-param cap. A fixed 1500-row chunk keeps a
        # wide margin even for CheckResult's full column set (a 5000-row agent batch
        # → 4 chunks).
        chunk_size = 1500
        inserted: list[CheckResult] = []
        for start in range(0, len(rows), chunk_size):
            stmt = (
                pg_insert(CheckResult)
                .values(rows[start : start + chunk_size])
                .on_conflict_do_nothing()
                .returning(CheckResult)
            )
            result = await db.execute(stmt)
            inserted.extend(result.scalars().all())
        return inserted

    @staticmethod
    async def runs_of_ids(
        db: AsyncSession, ids: list[UUID], since: datetime, until: datetime
    ) -> dict[UUID, set[tuple[UUID, datetime]]]:
        """The (check, timestamp) stored under each of `ids` between two moments, which
        bound how much of the table is read."""
        found: defaultdict[UUID, set[tuple[UUID, datetime]]] = defaultdict(set)
        rows = await db.execute(
            select(CheckResult.id, CheckResult.check_id, CheckResult.timestamp).where(
                CheckResult.id == any_(literal(ids, ARRAY(PG_UUID(as_uuid=True)))),
                CheckResult.timestamp.between(since, until),
            )
        )
        for result_id, check_id, timestamp in rows:
            found[result_id].add((check_id, timestamp))
        return found

    @staticmethod
    async def get_latest_results_for_agent_with_check(
        db: AsyncSession, agent_id: UUID, cutoff: datetime
    ) -> list[Row[CheckResult, Check]]:
        """
        For a single agent, return list of (CheckResult, Check) pairs where
        CheckResult is the latest per check_id since cutoff.

        Production reads the fleet in one round-trip through
        `get_latest_results_for_agents_with_check` below. This single-agent form
        is kept deliberately as that query's equivalence oracle in
        tests/test_batched_reads.py — it is the reference the batched shape is
        pinned against, not a leftover caller.
        """
        latest_subquery = (
            select(
                CheckResult.check_id,
                func.max(CheckResult.timestamp).label("max_timestamp"),
            )
            .where(
                and_(
                    CheckResult.agent_id == agent_id,
                    CheckResult.timestamp >= cutoff,
                )
            )
            .group_by(CheckResult.check_id)
            .subquery()
        )

        results_query = (
            select(CheckResult, Check)
            .join(Check, CheckResult.check_id == Check.id)
            .join(
                latest_subquery,
                and_(
                    CheckResult.check_id == latest_subquery.c.check_id,
                    CheckResult.timestamp == latest_subquery.c.max_timestamp,
                ),
            )
            .where(
                and_(
                    CheckResult.agent_id == agent_id,
                    # Same bound as the subquery. Semantically free — the join already
                    # pins timestamp to a max_timestamp that is >= cutoff by
                    # construction — but WITHOUT it the outer scan carries no time
                    # predicate, so TimescaleDB cannot exclude chunks and reads every
                    # chunk this agent has ever written. Measured on a 55M-row table:
                    # 697,170 buffers -> 550, and startup stopped blowing the 5s
                    # statement_timeout.
                    CheckResult.timestamp >= cutoff,
                )
            )
        )
        result = await db.execute(results_query)
        return list(result.all())

    @staticmethod
    async def get_latest_results_for_agents_with_check(
        db: AsyncSession, agent_ids: Sequence[UUID], cutoff: datetime
    ) -> list[Row[CheckResult, Check]]:
        """The single-agent read above, widened to many agents in one query.

        Same shape and same time bound — only the agent predicate changes from
        `== one` to `IN (many)`. Chunk exclusion is driven by the timestamp
        predicate, which is unchanged, so the scan covers the same chunks once
        instead of once per agent (the Prometheus rebuild used to issue one
        query per agent in the fleet).

        Returns:
            (CheckResult, Check) pairs — the latest result per check since cutoff.
        """
        if not agent_ids:
            return []

        latest_subquery = (
            select(
                CheckResult.check_id,
                func.max(CheckResult.timestamp).label("max_timestamp"),
            )
            .where(
                and_(
                    CheckResult.agent_id.in_(agent_ids),
                    CheckResult.timestamp >= cutoff,
                )
            )
            .group_by(CheckResult.check_id)
            .subquery()
        )

        results_query = (
            select(CheckResult, Check)
            .join(Check, CheckResult.check_id == Check.id)
            .join(
                latest_subquery,
                and_(
                    CheckResult.check_id == latest_subquery.c.check_id,
                    CheckResult.timestamp == latest_subquery.c.max_timestamp,
                ),
            )
            .where(
                and_(
                    CheckResult.agent_id.in_(agent_ids),
                    # Carries the time predicate onto the outer scan too — see
                    # the note on the single-agent version above.
                    CheckResult.timestamp >= cutoff,
                )
            )
        )
        result = await db.execute(results_query)
        return list(result.all())

    @staticmethod
    async def get_search_text(db: AsyncSession) -> SearchText:
        """What a search of the checks in use matches, as a viewer is shown them:
        read once for the several searches of one page."""
        return await search_text(
            db,
            select(Check.id, Check.display_name, Check.target)
            .join(Agent, Check.agent_id == Agent.id)
            .where(_in_use()),
            full_target=False,
        )

    @staticmethod
    async def _filtered[Q: Select[*tuple[Any, ...]]](
        db: AsyncSession,
        query: Q,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        search: str | None = None,
        check_ids: list[UUID] | None = None,
        *,
        search_full_target: bool = False,
        exclude_tags: list[str] | None = None,
        searched: SearchText | None = None,
        placement: Placement | None = None,
        page_tags: list[str] | None = None,
    ) -> Q:
        """`query`, which joins each check to its agent, held to the checks the
        dashboard lists under these filters: the one rule of what it shows, counts
        and acts on. `tags` and `page_tags` each ask for any one of theirs."""
        conditions: list[ColumnElement[bool]] = [_in_use()]

        if check_ids:
            conditions.append(Check.id.in_(check_ids))

        if agent_id:
            conditions.append(Agent.id == agent_id)

        if check_type:
            conditions.append(Check.check_type == check_type)

        for any_of in filter(None, (tags, page_tags)):
            # Overlap (&&): a check matches if its own tags OR its agent's tags
            # share ANY of the requested tags (OR semantics).
            tag_array = cast(any_of, ARRAY(Check.tags.type.item_type))
            conditions.append(
                or_(
                    Check.tags.op("&&")(tag_array),
                    Agent.tags.op("&&")(tag_array),
                )
            )

        if exclude_tags:
            left_out = cast(exclude_tags, ARRAY(Check.tags.type.item_type))
            # A check, or an agent, with no tags at all has none of these.
            conditions.extend(
                not_(func.coalesce(tags_of.bool_op("&&")(left_out), False))
                for tags_of in (Check.tags, Agent.tags)
            )

        if search:
            matching = (
                ids_with_text(searched, search)
                if searched is not None
                else await ids_matching_search(
                    db,
                    select(Check.id, Check.display_name, Check.target)
                    .join(Agent, Check.agent_id == Agent.id)
                    .where(*conditions),
                    search,
                    full_target=search_full_target,
                )
            )
            # One array, not one parameter an id: a statement takes 32,767.
            conditions.append(
                Check.id == any_(cast(matching, ARRAY(PG_UUID(as_uuid=True))))
            )

        if status in set(CheckHealthStatus):
            current = current_result(placement or Placement())
            query = query.outerjoin(current, true())
            conditions.append(health_condition(current, CheckHealthStatus(status)))

        return query.where(and_(*conditions))

    @staticmethod
    async def get_checks_with_agents_filtered(
        db: AsyncSession,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        search: str | None = None,
        check_ids: list[UUID] | None = None,
        *,
        search_full_target: bool = False,
        exclude_tags: list[str] | None = None,
        searched: SearchText | None = None,
        placement: Placement | None = None,
        page_tags: list[str] | None = None,
        skip: int = 0,
        limit: int = 1000,
    ) -> tuple[Sequence[Row[Check, Agent]], int]:
        """
        Get filtered checks with their agents, paginated. A `status` filter
        needs `placement`, the agents that run each check placed by a selector.
        `searched` is `get_search_text`'s answer, for a caller that has it: the
        search then reads no rows.

        Returns:
            Tuple of (list of (Check, Agent) tuples, total count)
        """
        query = await CheckResultCRUD._filtered(
            db,
            select(Check, Agent)
            .join(Agent, Check.agent_id == Agent.id)
            .options(selectinload(Check.agent)),
            agent_id,
            check_type,
            status,
            tags,
            search,
            check_ids,
            search_full_target=search_full_target,
            exclude_tags=exclude_tags,
            searched=searched,
            placement=placement,
            page_tags=page_tags,
        )

        # Total count
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await db.execute(count_query)
        total = total_result.scalar_one()

        # Paginated results
        query = query.order_by(Agent.id, Check.display_name, Check.id)
        query = query.limit(limit).offset(skip)
        result = await db.execute(query)
        checks_and_agents = result.all()

        return checks_and_agents, total

    @staticmethod
    async def filtered_check_ids(
        db: AsyncSession,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        search: str | None = None,
        *,
        search_full_target: bool = False,
        exclude_tags: list[str] | None = None,
        searched: SearchText | None = None,
        placement: Placement | None = None,
        page_tags: list[str] | None = None,
    ) -> list[UUID]:
        """The id of every check `get_checks_with_agents_filtered` counts, unpaged
        and in the order it lists them."""
        query = await CheckResultCRUD._filtered(
            db,
            select(Check.id).join(Agent, Check.agent_id == Agent.id),
            agent_id,
            check_type,
            status,
            tags,
            search,
            search_full_target=search_full_target,
            exclude_tags=exclude_tags,
            searched=searched,
            placement=placement,
            page_tags=page_tags,
        )
        result = await db.execute(
            query.order_by(Agent.id, Check.display_name, Check.id)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_latest_results_batch(
        db: AsyncSession, check_ids: list[UUID], cutoff_minutes: int = 32
    ) -> dict[UUID, AggregateRow]:
        """
        Batch query latest results for multiple checks.

        Each check's newest result within its silence threshold
        (app.core.liveness) or `cutoff_minutes`, whichever is longer: one
        index probe per check, so a long-interval check is not cut off by a
        window sized for short ones.

        Returns:
            Map of check_id to latest result row
        """
        if not check_ids:
            return {}

        lookback = func.greatest(silent_after_seconds(), cutoff_minutes * 60)
        latest = (
            select(CheckResult.success, CheckResult.latency_ms, CheckResult.timestamp)
            .where(
                CheckResult.check_id == Check.id,
                CheckResult.timestamp
                >= literal(utc_now(), DateTime(timezone=True))
                - func.make_interval(0, 0, 0, 0, 0, 0, lookback),
            )
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
            .lateral("latest_result")
        )
        query = (
            select(
                Check.id.label("check_id"),
                latest.c.success,
                latest.c.latency_ms,
                latest.c.timestamp,
            )
            .select_from(Check)
            .join(latest, true())
            .where(Check.id.in_(check_ids))
        )
        result = await db.execute(query)
        return {row.check_id: row for row in result.all()}

    @staticmethod
    async def latest_result_times(
        db: AsyncSession, check_ids: Sequence[UUID], since: datetime
    ) -> dict[UUID, datetime]:
        """Each check's newest result time at or after `since`; a check with
        none in that window is absent."""
        if not check_ids:
            return {}
        result = await db.execute(
            select(CheckResult.check_id, func.max(CheckResult.timestamp))
            .where(
                and_(
                    CheckResult.check_id.in_(check_ids),
                    CheckResult.timestamp >= since,
                )
            )
            .group_by(CheckResult.check_id)
        )
        return dict(result.all())

    @staticmethod
    async def newest_result_times(
        db: AsyncSession, check_ids: Sequence[UUID]
    ) -> dict[UUID, datetime]:
        """Each check's newest result time, however old; a check that never
        reported is absent. One backward index probe per check, in one query."""
        if not check_ids:
            return {}
        newest = (
            select(CheckResult.timestamp)
            .where(CheckResult.check_id == Check.id)
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
            .lateral("newest_result")
        )
        result = await db.execute(
            select(Check.id, newest.c.timestamp)
            .select_from(Check)
            .join(newest, true())
            .where(Check.id.in_(check_ids))
        )
        return dict(result.all())

    @staticmethod
    async def slow_clock_result_times(
        db: AsyncSession, pairs: Sequence[tuple[UUID, UUID]], now: datetime
    ) -> dict[UUID, datetime]:
        """Each check's newest result time of the agents whose clocks run
        behind (`clock_behind_seconds`), by the server's clock, however old:
        `pairs` are each check and an agent of it.

        A stamp plus the lag that would fall after `now` was not made by the
        slow clock (it is from before the clock was set back) and is passed
        over. One backward index probe per pair, in one query.
        """
        if not pairs:
            return {}
        uuids = ARRAY(PG_UUID(as_uuid=True))
        pair = (
            func.unnest(
                cast([check_id for check_id, _ in pairs], uuids),
                cast([agent_id for _, agent_id in pairs], uuids),
            )
            .table_valued(
                column("check_id", PG_UUID(as_uuid=True)),
                column("agent_id", PG_UUID(as_uuid=True)),
            )
            .render_derived(name="pair")
        )
        newest = (
            select(CheckResult.timestamp)
            .where(
                CheckResult.check_id == pair.c.check_id,
                CheckResult.agent_id == pair.c.agent_id,
                CheckResult.timestamp
                <= literal(now + CLOCK_LAG_MARGIN, DateTime(timezone=True))
                - func.make_interval(0, 0, 0, 0, 0, 0, Agent.clock_behind_seconds),
            )
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
            .lateral("newest_result")
        )
        result = await db.execute(
            select(pair.c.check_id, newest.c.timestamp, Agent.clock_behind_seconds)
            .select_from(pair)
            .join(Agent, Agent.id == pair.c.agent_id)
            .join(newest, true())
            .where(Agent.clock_behind_seconds.is_not(None))
        )
        times: dict[UUID, datetime] = {}
        for check_id, stamped, behind in result.all():
            at = min(stamped + timedelta(seconds=behind), now)
            times[check_id] = max(times.get(check_id, at), at)
        return times

    @staticmethod
    async def count_deleted_with_agent(db: AsyncSession, agent_id: UUID) -> int:
        """Stored results that deleting the agent removes: those of the checks
        it owns and those it reported for other checks (both cascade).

        Every stored row counts, however old: retention drops whole chunks, so
        rows past its window can still be there, and the cascade removes them.
        The time bound is the oldest chunk's start, which no stored row
        precedes. Two counts, each on its own index (check_id, then agent_id),
        rather than one OR that no index serves.
        """
        oldest: datetime | None = (
            await db.execute(
                text(
                    "SELECT min(range_start) FROM timescaledb_information.chunks"
                    " WHERE hypertable_name = 'check_results'"
                )
            )
        ).scalar_one()
        if oldest is None:
            return 0
        owned = list(
            (await db.execute(select(Check.id).where(Check.agent_id == agent_id)))
            .scalars()
            .all()
        )
        of_owned = 0
        if owned:
            of_owned = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(CheckResult)
                        .where(
                            CheckResult.check_id.in_(owned),
                            CheckResult.timestamp >= oldest,
                        )
                    )
                ).scalar_one()
            )
        reported = (
            select(func.count())
            .select_from(CheckResult)
            .where(CheckResult.agent_id == agent_id, CheckResult.timestamp >= oldest)
        )
        if owned:
            reported = reported.where(CheckResult.check_id.not_in(owned))
        return of_owned + int((await db.execute(reported)).scalar_one())

    @staticmethod
    async def newest_result_after(
        db: AsyncSession, check_id: UUID, after: datetime
    ) -> datetime | None:
        """The check's newest result time later than `after`, if any: one
        backward index probe, bounded below by `after`."""
        result = await db.execute(
            select(CheckResult.timestamp)
            .where(CheckResult.check_id == check_id, CheckResult.timestamp > after)
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_current_results_batch(
        db: AsyncSession,
        check_ids: Sequence[UUID],
        *,
        placement: Placement,
        at: datetime | None = None,
    ) -> dict[UUID, AggregateRow]:
        """Each check's current result (`current_result()`), as of `at` (now by
        default): success, latency_ms, timestamp, slow_ms. A check with none is left out:
        it is silent."""
        if not check_ids:
            return {}
        current = current_result(placement, at)
        query = (
            select(
                Check.id.label("check_id"),
                current.c.success,
                current.c.latency_ms,
                current.c.timestamp,
                current.c.slow_ms,
            )
            .select_from(Check)
            .join(current, true())
            .where(Check.id.in_(check_ids))
        )
        result = await db.execute(query)
        return {row.check_id: row for row in result.all()}

    @staticmethod
    async def get_24h_stats_batch(
        db: AsyncSession, check_ids: list[UUID]
    ) -> dict[UUID, ResultCounts]:
        """Each check's results and successes in the last 24 hours, for the checks
        that reported any, read as `get_uptime_counts_bulk` reads a window."""
        counts = await CheckResultCRUD.get_uptime_counts_bulk(db, check_ids, (24,))
        return {
            check_id: per_window[24]
            for check_id, per_window in counts.items()
            if per_window[24].total
        }

    @staticmethod
    async def get_minute_bars_results(
        db: AsyncSession, check_ids: list[UUID], minutes: int = 15
    ) -> list[AggregateRow]:
        """
        Get all results from last N minutes for multiple checks, as `_drawn_results`
        dates them.

        Returns:
            (check_id, timestamp, success, latency_ms, http_status_code) rows,
            newest first
        """
        if not check_ids:
            return []

        drawn = _drawn_results(check_ids, minutes)
        result = await db.execute(select(drawn).order_by(desc(drawn.c.timestamp)))
        return list(result.all())

    @staticmethod
    async def get_status_summary_data(
        db: AsyncSession, *, placement: Placement
    ) -> dict[str, Any]:
        """
        Get all data needed for status summary header. The enabled checks are
        counted up and down as each one's row shows it (`current_result()`).

        Returns:
            Dict with total_checks, enabled_checks, up_count, down_count, degraded_count,
            active_agents, overall_total, overall_successful
        """
        cutoff_24h = utc_now() - timedelta(hours=24)

        # Total checks: those the dashboard lists (see _in_use)
        in_use = select(func.count(Check.id)).join(Agent, Check.agent_id == Agent.id)
        total_checks_result = await db.execute(in_use.where(_in_use()))
        total_checks = total_checks_result.scalar_one()

        # Enabled checks
        enabled_checks_result = await db.execute(
            in_use.where(_in_use(), Check.enabled.is_(True))
        )
        enabled_checks = enabled_checks_result.scalar_one()

        # Up and down among them
        current = current_result(placement)
        health = (
            await db.execute(
                select(
                    func.count().filter(current.c.success.is_(True)).label("up"),
                    func.count().filter(current.c.success.is_(False)).label("down"),
                    func.count()
                    .filter(current.c.slow_ms.is_not(None))
                    .label("degraded"),
                )
                .select_from(Check)
                .join(Agent, Check.agent_id == Agent.id)
                .join(current, true())
                .where(_in_use(), Check.enabled.is_(True))
            )
        ).one()

        # The agents that report now
        active_agents_result = await db.execute(
            select(func.count(Agent.id)).where(agent_reporting())
        )
        active_agents = active_agents_result.scalar_one()

        # Overall 24h stats, of the checks the dashboard lists
        overall_stats_result = await db.execute(
            select(
                func.count(CheckResult.id).label("total"),
                func.sum(func.cast(CheckResult.success, Integer)).label("successful"),
            ).where(
                CheckResult.timestamp >= cutoff_24h,
                CheckResult.check_id.in_(
                    select(Check.id)
                    .join(Agent, Check.agent_id == Agent.id)
                    .where(_in_use())
                ),
            )
        )
        overall_stats = overall_stats_result.one()

        return {
            "total_checks": total_checks,
            "enabled_checks": enabled_checks,
            "up_count": health.up,
            "down_count": health.down,
            "degraded_count": health.degraded,
            "active_agents": active_agents,
            "overall_total": overall_stats.total,
            "overall_successful": overall_stats.successful,
        }

    # ------------------------------------------------------------------
    # Check detail queries (from check_detail_view_service)
    # ------------------------------------------------------------------

    @staticmethod
    async def get_check_with_agent(
        db: AsyncSession, check_id: UUID
    ) -> Row[Check, Agent] | None:
        """
        Get check with its agent by check ID.

        Returns:
            Tuple of (Check, Agent) or None
        """
        query = (
            select(Check, Agent)
            .join(Agent, Check.agent_id == Agent.id)
            .where(Check.id == check_id)
        )
        result = await db.execute(query)
        return result.one_or_none()

    @staticmethod
    async def get_bucketed_history(
        db: AsyncSession,
        check_id: UUID,
        hours: int,
        *,
        since: datetime | None = None,
        width: timedelta | None = None,
    ) -> list[AggregateRow]:
        """
        Get time-bucketed check result history using TimescaleDB time_bucket.

        It holds the results since `since`, or of the last `hours`, in buckets of
        `width`, or of the range's usual one (`bucket_width`): at most MAX_POINTS.

        Returns:
            List of result rows with bucket_time, success, latency_ms, `errors`
            (the bucket's distinct errors), `size_noted` (whether any of its
            results' metrics are the agent's size note), `nameservers` (the
            distinct `"nameserver"` values its failed results' metrics hold, each
            as the JSON string it is stored as), `error_kinds` (the distinct kinds
            of its failed results, None among them for one with none) and
            `metrics` (its newest result's). Each error is judged by its own result, so the bucket keeps
            them apart and carries what judging them reads, never more than one
            copy of a value however many results hold it.
        """
        history_query = text(
            """
            SELECT
                time_bucket(CAST(:bucket AS interval), timestamp) as bucket_time,
                check_id,
                BOOL_AND(success) as success,
                AVG(latency_ms) as latency_ms,
                ARRAY_AGG(DISTINCT error) FILTER (WHERE error IS NOT NULL)
                    as errors,
                COALESCE(BOOL_OR(metrics LIKE '%"metrics_truncated"%'), false)
                    as size_noted,
                ARRAY_AGG(
                    DISTINCT substring(metrics FROM :nameserver_value)
                ) FILTER (
                    WHERE error IS NOT NULL AND metrics LIKE '%"nameserver"%'
                ) as nameservers,
                ARRAY_AGG(DISTINCT error_kind) FILTER (WHERE error IS NOT NULL)
                    as error_kinds,
                (ARRAY_AGG(metrics ORDER BY timestamp DESC))[1] as metrics
            FROM check_results
            WHERE check_id = :check_id
                AND timestamp >= :cutoff
            GROUP BY bucket_time, check_id
            ORDER BY bucket_time ASC
            LIMIT :max_points
            """
        )
        result = await db.execute(
            history_query,
            {
                "check_id": check_id,
                "cutoff": since or utc_now() - timedelta(hours=hours),
                "bucket": width or bucket_width(timedelta(hours=hours)),
                "max_points": MAX_POINTS,
                "nameserver_value": _NAMESERVER_VALUE,
            },
        )
        return list(result.all())

    @staticmethod
    async def get_raw_results_for_status_bar(
        db: AsyncSession, check_id: UUID, minutes: int = 30
    ) -> list[CheckResult]:
        """
        Get raw check results for status bar display.

        Returns:
            List of CheckResult objects ordered by timestamp desc
        """
        cutoff = utc_now() - timedelta(minutes=minutes)
        query = (
            select(CheckResult)
            .where(
                and_(
                    CheckResult.check_id == check_id,
                    CheckResult.timestamp >= cutoff,
                )
            )
            .order_by(desc(CheckResult.timestamp))
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    @staticmethod
    async def get_check_detail_stats(
        db: AsyncSession, check_id: UUID, hours: int, *, since: datetime | None = None
    ) -> AggregateRow:
        """
        Get stats for check detail panel (count, success, latencies) since `since`,
        or over the last `hours`.

        Returns:
            Row with total, successful, avg_latency, min_latency, max_latency
        """
        cutoff = since or utc_now() - timedelta(hours=hours)
        query = select(
            func.count(CheckResult.id).label("total"),
            func.sum(func.cast(CheckResult.success, Integer)).label("successful"),
            func.avg(CheckResult.latency_ms).label("avg_latency"),
            func.min(CheckResult.latency_ms).label("min_latency"),
            func.max(CheckResult.latency_ms).label("max_latency"),
        ).where(
            and_(
                CheckResult.check_id == check_id,
                CheckResult.timestamp >= cutoff,
            )
        )
        result = await db.execute(query)
        return result.one()

    @staticmethod
    async def get_latest_result_for_check(
        db: AsyncSession, check_id: UUID
    ) -> CheckResult | None:
        """
        Get the most recent result for a check.

        Returns:
            CheckResult or None
        """
        query = (
            select(CheckResult)
            .where(CheckResult.check_id == check_id)
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
        )
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def list_page_for_check(
        db: AsyncSession,
        check_id: UUID,
        since: datetime,
        until: datetime,
        *,
        success: bool | None = None,
        skip: int,
        limit: int,
    ) -> tuple[list[CheckResult], int]:
        """One page of `check_id`'s results in [since, until], newest first, and
        how many there are: those that passed or failed alone, by `success`.
        `response_data` is left unloaded."""
        window = and_(
            CheckResult.check_id == check_id,
            CheckResult.timestamp >= since,
            CheckResult.timestamp <= until,
            true() if success is None else CheckResult.success.is_(success),
        )
        total = await db.scalar(
            select(func.count()).select_from(CheckResult).where(window)
        )
        result = await db.execute(
            select(CheckResult)
            .where(window)
            .order_by(desc(CheckResult.timestamp), desc(CheckResult.id))
            .limit(limit)
            .offset(skip)
            .options(defer(CheckResult.response_data))
        )
        return list(result.scalars().all()), int(total or 0)

    @staticmethod
    async def get_result_of_check(
        db: AsyncSession, check_id: UUID, check_result_id: UUID
    ) -> CheckResult | None:
        """`check_result_id` among `check_id`'s results. The agent chooses a
        result's id, so the same id can name a result of another check."""
        query = (
            select(CheckResult)
            .where(
                CheckResult.check_id == check_id,
                CheckResult.id == check_result_id,
            )
            # An id an agent used twice names its newest result.
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
        )
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_latest_kept_answer(
        db: AsyncSession, check_id: UUID, since: datetime
    ) -> KeptAnswer | None:
        """The newest of the check's results since `since` that kept an answer."""
        result = await db.execute(
            select(CheckResult.timestamp, CheckResult.response_data)
            .where(
                CheckResult.check_id == check_id,
                CheckResult.timestamp >= since,
                CheckResult.response_data.is_not(None),
            )
            .order_by(desc(CheckResult.timestamp))
            .limit(1)
        )
        row = result.one_or_none()
        return None if row is None else KeptAnswer(row.timestamp, row.response_data)

    @staticmethod
    async def list_runs(
        db: AsyncSession,
        check_id: UUID,
        *,
        limit: int,
        since: datetime | None = None,
        before: datetime | None = None,
        success: bool | None = None,
        result_id: UUID | None = None,
    ) -> list[Row[UUID, datetime, bool, float | None, str | None]]:
        """(id, timestamp, success, latency_ms, agent_name) of the check's newest
        `limit` results, newest first: those from `since`, before `before`, that
        passed or failed by `success`, or the one of `result_id`, when given."""
        conditions = [CheckResult.check_id == check_id]
        if since is not None:
            conditions.append(CheckResult.timestamp >= since)
        if before is not None:
            conditions.append(CheckResult.timestamp < before)
        if success is not None:
            conditions.append(CheckResult.success.is_(success))
        if result_id is not None:
            conditions.append(CheckResult.id == result_id)
        result = await db.execute(
            select(
                CheckResult.id,
                CheckResult.timestamp,
                CheckResult.success,
                CheckResult.latency_ms,
                Agent.agent_name,
            )
            .outerjoin(Agent, Agent.id == CheckResult.agent_id)
            .where(*conditions)
            .order_by(desc(CheckResult.timestamp), desc(CheckResult.id))
            .limit(limit)
        )
        return list(result.all())

    @staticmethod
    def attach_unstored(result: CheckResult, check: Check) -> None:
        """Give a result that is not to be stored its check and agent, without
        bringing it into the session."""
        set_committed_value(result, "check", check)
        set_committed_value(result, "agent", check.agent)

    @staticmethod
    async def list_for_check_at(
        db: AsyncSession, check_id: UUID, timestamps: Sequence[datetime]
    ) -> list[CheckResult]:
        """A check's results at these instants, oldest first.

        `(check_id, timestamp)` is a result's unique key; the timestamps also
        bound the scan to the chunks that can hold them.
        """
        if not timestamps:
            return []
        result = await db.execute(
            select(CheckResult)
            .where(
                CheckResult.check_id == check_id,
                CheckResult.timestamp.in_(timestamps),
                CheckResult.timestamp >= min(timestamps),
                CheckResult.timestamp <= max(timestamps),
            )
            .order_by(CheckResult.timestamp)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_check_result_by_id(
        db: AsyncSession, check_result_id: UUID
    ) -> CheckResult | None:
        """A check result by its id alone, which an agent can have used twice."""
        query = select(CheckResult).where(CheckResult.id == check_result_id).limit(1)
        result = await db.execute(query)
        return result.scalar_one_or_none()

    @staticmethod
    async def passed(
        db: AsyncSession, check_id: UUID, result_id: UUID, ran_at: datetime
    ) -> bool | None:
        """Whether this run of the check passed; None while its result is not stored.
        The timestamp bounds the scan, a second either way for a stamp the agent wrote
        in two forms."""
        slack = timedelta(seconds=1)
        return await db.scalar(
            select(CheckResult.success).where(
                CheckResult.check_id == check_id,
                CheckResult.id == result_id,
                CheckResult.timestamp.between(ran_at - slack, ran_at + slack),
            )
        )

    @staticmethod
    async def get_artifacts_for_result(
        db: AsyncSession,
        check_id: UUID,
        check_result_id: UUID,
        check_result_timestamp: datetime,
    ) -> list[CheckArtifact | LatestPassArtifact]:
        """
        Get the artifacts of `check_id` for one of its check results, from both tables
        that hold them.

        check_artifacts is a hypertable partitioned by created_at, so the scan is
        bounded to a ±1-day window around the result's timestamp for chunk
        exclusion. Artifacts are written within seconds of the check result, so
        the window is result-identical, not a behaviour change.

        Returns:
            The artifacts, without their bytes, oldest first
        """
        window = timedelta(days=1)
        query = (
            select(CheckArtifact)
            .options(defer(CheckArtifact.data, raiseload=True))
            .where(
                and_(
                    CheckArtifact.check_id == check_id,
                    CheckArtifact.check_result_id == check_result_id,
                    CheckArtifact.created_at >= check_result_timestamp - window,
                    CheckArtifact.created_at <= check_result_timestamp + window,
                )
            )
            .order_by(CheckArtifact.created_at)
        )
        latest = await db.scalars(
            select(LatestPassArtifact)
            .options(defer(LatestPassArtifact.data, raiseload=True))
            .where(
                LatestPassArtifact.check_id == check_id,
                LatestPassArtifact.check_result_id == check_result_id,
            )
        )
        return sorted(
            [*latest, *await db.scalars(query)],
            key=lambda artifact: artifact.created_at,
        )

    # ------------------------------------------------------------------
    # Dashboard queries (from dashboard_view_service)
    # ------------------------------------------------------------------

    @staticmethod
    async def get_uptime_counts_bulk(
        db: AsyncSession, check_ids: Sequence[UUID], windows_hours: Sequence[int]
    ) -> UptimeCounts:
        """Each check's (results, successful) in each window, `windows_hours` hours
        back from now, in two queries whatever the number of checks and windows.

        Whole hours are read from `check_results_hourly`, and only the edges from
        raw results: the part-hour at a window's start, everything before the
        aggregate's first hour (none, unless its retention was once shorter than
        the window), and everything after its last settled hour (two to three
        hours). Counting a
        90-day window of raw results passed the statement timeout; the counts are
        the same. A result written into an hour after it was materialized is
        counted at the aggregate's next refresh. With no aggregate rows yet (a new
        install), every window is read raw.
        """
        counts: UptimeCounts = {
            check_id: dict.fromkeys(windows_hours, ResultCounts(0, 0))
            for check_id in check_ids
        }
        if not check_ids or not windows_hours:
            return counts
        now = utc_now()
        earliest_start = now - timedelta(hours=max(windows_hours))
        # An aggregate older than every window holds nothing they read.
        rolled_from, watermark = (
            await db.execute(
                select(func.min(_HOURLY.c.bucket), func.max(_HOURLY.c.bucket)).where(
                    _HOURLY.c.bucket >= earliest_start
                )
            )
        ).one()
        # Trust only hours the hourly policy (end_offset 1 hour, run every hour)
        # has refreshed after they ended: a refresh by hand can materialize an
        # hour still in progress, which the policy refreshes again only once it is
        # an hour old. Raw results cover everything newer.
        rolled_to = (
            min(
                watermark + _HOUR,
                (now - _SETTLED).replace(minute=0, second=0, microsecond=0),
            )
            if watermark is not None
            else None
        )

        stamp = CheckResult.timestamp
        raw_ranges: dict[int, ColumnElement[bool]] = {}
        hour_ranges: dict[int, tuple[datetime, datetime]] = {}
        for hours in windows_hours:
            start = now - timedelta(hours=hours)
            whole_from = _next_hour(start)
            if rolled_from is not None:
                whole_from = max(whole_from, rolled_from)
            if rolled_to is not None and rolled_to > whole_from:
                hour_ranges[hours] = (whole_from, rolled_to)
                raw_ranges[hours] = or_(
                    and_(stamp >= start, stamp < whole_from), stamp >= rolled_to
                )
            else:
                raw_ranges[hours] = stamp >= start

        succeeded = cast(CheckResult.success, Integer)
        raw = await db.execute(
            select(
                CheckResult.check_id,
                *(
                    labelled
                    for hours, in_window in raw_ranges.items()
                    for labelled in (
                        func.count().filter(in_window).label(f"n{hours}"),
                        func.coalesce(func.sum(succeeded).filter(in_window), 0).label(
                            f"ok{hours}"
                        ),
                    )
                ),
            )
            # The plain lower bound lets TimescaleDB skip every older chunk; the
            # ranges inside the OR alone do not.
            .where(
                CheckResult.check_id.in_(check_ids),
                CheckResult.timestamp >= earliest_start,
                or_(*raw_ranges.values()),
            )
            .group_by(CheckResult.check_id)
        )
        for row in raw.mappings():
            for hours in windows_hours:
                counts[row["check_id"]][hours] = ResultCounts(
                    int(row[f"n{hours}"]), int(row[f"ok{hours}"])
                )

        if hour_ranges:
            bucket = _HOURLY.c.bucket
            # success_rate is SUM(success)/COUNT(*)*100 as a float: back to a count.
            ok_in_hour = func.round(
                _HOURLY.c.check_count * _HOURLY.c.success_rate / 100
            )
            earliest = min(whole_from for whole_from, _ in hour_ranges.values())
            hourly = await db.execute(
                select(
                    _HOURLY.c.check_id,
                    *(
                        labelled
                        for hours, (whole_from, until) in hour_ranges.items()
                        for labelled in (
                            func.coalesce(
                                func.sum(_HOURLY.c.check_count).filter(
                                    bucket >= whole_from, bucket < until
                                ),
                                0,
                            ).label(f"n{hours}"),
                            func.coalesce(
                                func.sum(ok_in_hour).filter(
                                    bucket >= whole_from, bucket < until
                                ),
                                0,
                            ).label(f"ok{hours}"),
                        )
                    ),
                )
                .where(
                    _HOURLY.c.check_id.in_(check_ids),
                    bucket >= earliest,
                    bucket < rolled_to,
                )
                .group_by(_HOURLY.c.check_id)
            )
            for row in hourly.mappings():
                for hours in hour_ranges:
                    total, ok = counts[row["check_id"]][hours]
                    counts[row["check_id"]][hours] = ResultCounts(
                        total + int(row[f"n{hours}"]), ok + int(row[f"ok{hours}"])
                    )
        return counts

    @staticmethod
    async def get_last_failure_timestamps_bulk(
        db: AsyncSession, check_ids: list[UUID], hours: int = 168
    ) -> list[Row[UUID, datetime]]:
        """
        Get last failure timestamp for multiple checks.

        Returns:
            List of rows with check_id, last_failure_at
        """
        if not check_ids:
            return []

        cutoff = utc_now() - timedelta(hours=hours)
        query = (
            select(
                CheckResult.check_id,
                func.max(CheckResult.timestamp).label("last_failure_at"),
            )
            .where(
                and_(
                    CheckResult.check_id.in_(check_ids),
                    CheckResult.timestamp >= cutoff,
                    CheckResult.success.is_(False),
                )
            )
            .group_by(CheckResult.check_id)
        )
        result = await db.execute(query)
        return list(result.all())

    @staticmethod
    async def get_results_for_status_bars_bulk(
        db: AsyncSession, check_ids: list[UUID], minutes: int = 32
    ) -> list[tuple[UUID, datetime, bool, float | None, int | None]]:
        """
        Get results for status bars for multiple checks.

        Selects only what a status bar reads, not the full row and its metrics,
        each dated as `_drawn_results` dates it.

        Returns:
            (check_id, timestamp, success, latency_ms, http_status_code) rows,
            ordered by check_id, timestamp desc
        """
        if not check_ids:
            return []

        drawn = _drawn_results(check_ids, minutes)
        result = await db.execute(
            select(drawn).order_by(drawn.c.check_id, desc(drawn.c.timestamp))
        )
        return [
            (check_id, timestamp, success, latency_ms, http_status_code)
            for check_id, timestamp, success, latency_ms, http_status_code in result
        ]

    @staticmethod
    async def get_bucketed_status_bars_bulk(
        db: AsyncSession,
        check_ids: list[UUID],
        minutes: int = 32,
        bucket_minutes: int = 1,
    ) -> list[AggregateRow]:
        """
        Get aggregated status bar data bucketed by time interval.
        Aggregates in SQL for performance on larger time ranges. Each result is
        dated as `_drawn_results` dates it, and one stamped ahead of now is in the
        current bucket.

        Returns:
            List of rows with (check_id, bucket_start, success_count, fail_count,
            avg_latency, max_latency, http_status_code) ordered by check_id,
            bucket_start desc
        """
        if not check_ids:
            return []

        drawn = _drawn_results(check_ids, minutes)
        rows = (
            select(
                drawn.c.check_id,
                func.time_bucket(
                    timedelta(minutes=bucket_minutes),
                    func.least(
                        drawn.c.timestamp, literal(utc_now(), DateTime(timezone=True))
                    ),
                ).label("bucket_start"),
                drawn.c.timestamp,
                drawn.c.success,
                drawn.c.latency_ms,
                drawn.c.http_status_code,
            )
        ).subquery("bucketed")
        result = await db.execute(
            select(
                rows.c.check_id,
                rows.c.bucket_start,
                func.count().filter(rows.c.success.is_(True)).label("success_count"),
                func.count().filter(rows.c.success.is_(False)).label("fail_count"),
                func.round(cast(func.avg(rows.c.latency_ms), Numeric), 1).label(
                    "avg_latency"
                ),
                func.max(rows.c.latency_ms).label("max_latency"),
                func.array_agg(
                    aggregate_order_by(rows.c.http_status_code, desc(rows.c.timestamp)),
                    type_=ARRAY(Integer),
                )[1].label("http_status_code"),
            )
            .group_by(rows.c.check_id, rows.c.bucket_start)
            .order_by(rows.c.check_id, desc(rows.c.bucket_start))
        )
        return list(result.all())
