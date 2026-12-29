"""Outage history CRUD - when checks failed, for how long, and how fast they answer."""

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    Row,
    bindparam,
    column,
    func,
    select,
    table,
    text,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.check_result_model import CheckResult

type AggregateRow = Row[*tuple[object, ...]]

# The hourly aggregate, as `app/db/database.py` creates it.
_HOURLY = table(
    "check_results_hourly",
    column("check_id", PG_UUID(as_uuid=True)),
    column("bucket", DateTime(timezone=True)),
    column("check_count", Integer),
    column("avg_latency", Float),
    column("success_rate", Float),
)

# The most failures one answer is made from: whole hours of them count as one.
MAX_PIECES = 100_000
# After every result.
_NEVER = datetime(9999, 1, 1, tzinfo=UTC)

_CHECK_IDS = bindparam("check_ids", type_=ARRAY(PG_UUID(as_uuid=True)))

# Each agent's runs of failures of each check since :start. The failures alone are read,
# by hours, and an hour with no success between its first and its last failure is taken
# whole (the agent's own success for a replicate check, whose agents each speak for
# themselves; any agent's for another, which may have been up elsewhere meanwhile). In
# the others each failure asks the index whether a success came between it and the one
# before: its agent's own, or, where the check has one place, another's that ran in its
# place. Ordering every result of the window would outlast the statement timeout.
#
# For a check with many such hours, a dead one first of all, asking by the hour would be
# slower than reading its results at once: `passed` says in which hours it had a success,
# and two hours next to each other without one are joined with no question.
#
# Each question names the window beside its own bounds: from those alone the database
# cannot tell which days to leave out before it asks, and opens every one there is.
#
# A run is also cut where its agent was silent, since the check may have been up
# elsewhere: runs with no success between them are joined again by the reader
# (`app/core/outage_span.py`). tests/insights/test_outages_against_results.py holds what
# this reads to every result.
_RUNS = """
    WITH failed_hours AS MATERIALIZED (
        SELECT
            check_id,
            agent_id,
            time_bucket(INTERVAL '1 hour', timestamp) AS hour,
            COUNT(*) AS results,
            MIN(timestamp) AS first_at,
            MAX(timestamp) AS last_at
        FROM check_results
        WHERE NOT success
            AND timestamp >= :start
            AND timestamp < :until
            AND (CAST(:check_ids AS uuid[]) IS NULL OR check_id = ANY(:check_ids))
        GROUP BY 1, 2, 3
    ),
    often AS MATERIALIZED (
        SELECT check_id FROM failed_hours
        WHERE results > 1
        GROUP BY check_id HAVING COUNT(*) >= 8
    ),
    passed AS MATERIALIZED (
        SELECT
            r.check_id,
            r.agent_id,
            time_bucket(INTERVAL '1 hour', r.timestamp) AS hour
        FROM often
        JOIN check_results r ON r.check_id = often.check_id
        WHERE r.success AND r.timestamp >= :start AND r.timestamp < :until
        GROUP BY 1, 2, 3
    ),
    judged AS (
        SELECT
            f.*,
            c.assignment_mode = 'replicate' AS replicate,
            often.check_id IS NOT NULL AND CASE
                WHEN c.assignment_mode = 'replicate' THEN here.check_id IS NULL
                ELSE anywhere.check_id IS NULL
            END AS none_passed
        FROM failed_hours f
        JOIN checks c ON c.id = f.check_id
        LEFT JOIN often ON often.check_id = f.check_id
        LEFT JOIN passed here
            ON here.check_id = f.check_id
            AND here.agent_id = f.agent_id
            AND here.hour = f.hour
        LEFT JOIN (SELECT DISTINCT check_id, hour FROM passed) anywhere
            ON anywhere.check_id = f.check_id AND anywhere.hour = f.hour
    ),
    hours AS MATERIALIZED (
        SELECT
            j.*,
            j.none_passed OR j.results = 1 OR NOT EXISTS (
                SELECT 1 FROM check_results s
                WHERE s.check_id = j.check_id
                    AND (NOT j.replicate OR s.agent_id = j.agent_id)
                    AND s.timestamp > j.first_at
                    AND s.timestamp < j.last_at
                    AND s.timestamp >= :start
                    AND s.timestamp < :until
                    AND s.success
            ) AS whole
        FROM judged j
    ),
    pieces AS (
        SELECT check_id, agent_id, hour, first_at, last_at, results, none_passed
        FROM hours
        WHERE whole
        UNION ALL
        SELECT r.check_id, r.agent_id, h.hour, r.timestamp, r.timestamp, 1, false
        FROM hours h
        JOIN check_results r
            ON r.check_id = h.check_id
            AND r.agent_id = h.agent_id
            AND r.timestamp >= h.first_at
            AND r.timestamp <= h.last_at
            AND r.timestamp >= :start
            AND r.timestamp < :until
        WHERE NOT h.whole AND NOT r.success
    ),
    newest AS MATERIALIZED (
        SELECT * FROM pieces ORDER BY last_at DESC LIMIT :most
    ),
    linked AS (
        SELECT
            *,
            LAG(last_at) OVER by_agent AS before,
            -- An hour between the two may hold successes alone: nothing here says so.
            none_passed AND LAG(none_passed) OVER by_agent
                AND hour - LAG(hour) OVER by_agent <= INTERVAL '1 hour' AS down_between
        FROM newest
        WINDOW by_agent AS (PARTITION BY check_id, agent_id ORDER BY first_at)
    ),
    numbered AS (
        SELECT
            l.check_id, l.agent_id, l.first_at, l.last_at, l.results,
            COUNT(*) FILTER (
                WHERE l.before IS NULL
                    OR l.first_at - l.before > make_interval(
                        secs => 60 + 3 * COALESCE(NULLIF(c.interval_seconds, 0), 60)
                    )
                    OR NOT l.down_between AND EXISTS (
                        SELECT 1 FROM check_results s
                        WHERE s.check_id = l.check_id
                            AND (
                                s.agent_id = l.agent_id
                                -- Another agent's ends it when it ran in place of
                                -- this one, not beside it, as in the past of a
                                -- check that was replicate then.
                                OR c.assignment_mode <> 'replicate'
                                AND l.first_at - l.before > make_interval(
                                    secs => 1.5 * COALESCE(
                                        NULLIF(c.interval_seconds, 0), 60
                                    )
                                )
                            )
                            AND s.timestamp > l.before
                            AND s.timestamp < l.first_at
                            AND s.timestamp >= :start
                            AND s.timestamp < :until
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
"""


class OutageHistoryCRUD:
    """Reads checks' runs of failures and their usual response times."""

    @staticmethod
    async def failure_runs(
        db: AsyncSession,
        since: datetime,
        *,
        limit: int,
        check_ids: Collection[UUID] | None = None,
        start: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[AggregateRow], bool]:
        """The `limit` runs of failures since `since` (of `check_ids`, when given) that
        failed last, the one that began last first, and whether those are all there
        were: check_id, agent_id, started_at, last_failed_at,
        failures, ended_at (None when nothing ended it yet), began_earlier (the result
        before the window failed too, looked for a day back, and a heartbeat's own period
        and grace further) and behind_seconds (its agent's clock's).

        The next success ends a run: the agent's own for a replicate check, whose
        agents each speak for themselves, and any agent's for another, which runs in
        one place at a time and may have moved.

        A long window is read in parts, each its own call, from `start` up to `until`:
        a run cut where two parts meet is joined again by the reader."""
        result = await db.execute(
            text(
                _RUNS
                + """
                SELECT
                    newest_runs.check_id,
                    newest_runs.agent_id,
                    newest_runs.started_at,
                    newest_runs.last_failed_at,
                    newest_runs.failures,
                    a.clock_behind_seconds AS behind_seconds,
                    (SELECT COUNT(*) FROM newest) AS pieces,
                    (
                        SELECT n.timestamp FROM check_results n
                        WHERE n.check_id = newest_runs.check_id
                            AND n.timestamp > newest_runs.last_failed_at
                            AND n.timestamp >= :start
                            AND n.success
                            AND (
                                c.assignment_mode <> 'replicate'
                                OR n.agent_id = newest_runs.agent_id
                            )
                        ORDER BY n.timestamp LIMIT 1
                    ) AS ended_at,
                    COALESCE((
                        SELECT NOT p.success AND p.timestamp < :since
                        FROM check_results p
                        -- Only an agent's first run can follow a result from before.
                        WHERE newest_runs.earliest
                            AND p.check_id = newest_runs.check_id
                            AND (
                                c.assignment_mode <> 'replicate'
                                OR p.agent_id = newest_runs.agent_id
                            )
                            AND p.timestamp < newest_runs.started_at
                            AND p.timestamp >= CAST(:since AS timestamptz)
                                - INTERVAL '40 days'
                            AND p.timestamp >= CAST(:since AS timestamptz)
                                - INTERVAL '1 day'
                                - make_interval(secs => COALESCE(
                                    c.interval_seconds + b.grace_seconds, 0
                                ))
                        ORDER BY p.timestamp DESC LIMIT 1
                    ), false) AS began_earlier
                FROM (
                    SELECT
                        *,
                        started_at = MIN(started_at) OVER (
                            PARTITION BY check_id, agent_id
                        ) AS earliest
                    FROM runs
                    ORDER BY last_failed_at DESC, check_id LIMIT :limit
                ) newest_runs
                JOIN checks c ON c.id = newest_runs.check_id
                LEFT JOIN heartbeats b ON b.check_id = c.id
                JOIN agents a ON a.id = newest_runs.agent_id
                ORDER BY newest_runs.started_at DESC, newest_runs.check_id
                """
            ).bindparams(_CHECK_IDS),
            {
                "since": since,
                "start": start or since,
                "until": until or _NEVER,
                "limit": limit,
                "most": MAX_PIECES,
                "check_ids": None if check_ids is None else list(check_ids),
            },
        )
        rows = list(result.all())
        whole = len(rows) < limit and (not rows or rows[0].pieces < MAX_PIECES)
        return rows, whole

    @staticmethod
    async def first_failures(
        db: AsyncSession,
        begun: Sequence[tuple[UUID, UUID | None, datetime]],
        since: datetime,
    ) -> list[tuple[datetime, bool]]:
        """When each outage of `begun` (its check, the agent whose it is or None for
        any, and a failure of it) began: its first failure after the success before,
        looked for from `since` on, and whether that
        success was found: without one it began earlier still. In the order asked."""
        if not begun:
            return []
        result = await db.execute(
            text(
                """
                SELECT
                    COALESCE(first.timestamp, w.failed_at) AS began,
                    up.timestamp IS NOT NULL AS found
                FROM unnest(:check_ids, :agent_ids, :failed_at)
                    WITH ORDINALITY AS w(check_id, agent_id, failed_at, place)
                LEFT JOIN LATERAL (
                    -- One branch runs for each outage. A named agent has its own, so
                    -- that its results are read by index, not the whole check's.
                    (
                        SELECT r.timestamp FROM check_results r
                        WHERE w.agent_id IS NULL
                            AND r.check_id = w.check_id AND r.success
                            AND r.timestamp >= :since AND r.timestamp < w.failed_at
                        ORDER BY r.timestamp DESC LIMIT 1
                    )
                    UNION ALL
                    (
                        SELECT r.timestamp FROM check_results r
                        WHERE r.agent_id = w.agent_id
                            AND r.check_id = w.check_id AND r.success
                            AND r.timestamp >= :since AND r.timestamp < w.failed_at
                        ORDER BY r.timestamp DESC LIMIT 1
                    )
                ) up ON true
                LEFT JOIN LATERAL (
                    SELECT r.timestamp FROM check_results r
                    WHERE r.check_id = w.check_id AND NOT r.success
                        AND (w.agent_id IS NULL OR r.agent_id = w.agent_id)
                        AND r.timestamp >= COALESCE(up.timestamp, :since)
                        AND r.timestamp <= w.failed_at
                    ORDER BY r.timestamp LIMIT 1
                ) first ON true
                ORDER BY w.place
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("failed_at", type_=ARRAY(DateTime(timezone=True))),
                bindparam("since", type_=DateTime(timezone=True)),
            ),
            {
                "check_ids": [check_id for check_id, _, _ in begun],
                "agent_ids": [agent_id for _, agent_id, _ in begun],
                "failed_at": [failed_at for _, _, failed_at in begun],
                "since": since,
            },
        )
        return [(row.began, row.found) for row in result]

    @staticmethod
    async def before_failures(
        db: AsyncSession,
        begun: Sequence[tuple[UUID, UUID | None, datetime, datetime]],
        *,
        most: int,
    ) -> list[AggregateRow]:
        """The `most` results of each check of `begun` (at the agent named, or at any for
        None) before the second time given, and none before the first: up_at (the last
        success among them), oldest_at, how many (results), and first_seen, when the
        agent named first registered. In the order asked."""
        result = await db.execute(
            text(
                """
                SELECT past.up_at, past.oldest_at, past.results, a.first_seen
                FROM unnest(:check_ids, :agent_ids, :since, :before)
                    WITH ORDINALITY AS w(check_id, agent_id, since, before, place)
                LEFT JOIN agents a ON a.id = w.agent_id
                CROSS JOIN LATERAL (
                    SELECT
                        MAX(s.timestamp) FILTER (WHERE s.success) AS up_at,
                        MIN(s.timestamp) AS oldest_at,
                        COUNT(*) AS results
                    FROM (
                        SELECT r.timestamp, r.success FROM check_results r
                        WHERE r.check_id = w.check_id
                            AND (w.agent_id IS NULL OR r.agent_id = w.agent_id)
                            AND r.timestamp >= w.since AND r.timestamp < w.before
                        ORDER BY r.timestamp DESC LIMIT :most
                    ) s
                ) past
                ORDER BY w.place
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
                bindparam("before", type_=ARRAY(DateTime(timezone=True))),
            ),
            {
                "check_ids": [check_id for check_id, _, _, _ in begun],
                "agent_ids": [agent_id for _, agent_id, _, _ in begun],
                "since": [since for _, _, since, _ in begun],
                "before": [before for _, _, _, before in begun],
                "most": most,
            },
        )
        return list(result.all())

    @staticmethod
    async def left_failing(
        db: AsyncSession, run_by: Sequence[tuple[UUID, UUID, datetime]]
    ) -> list[tuple[UUID, UUID, datetime]]:
        """The (check, agent, when) of each agent of `run_by` whose latest result of
        the check failed, no older than the time given with it (its clock's lag
        before that, for a slow one)."""
        if not run_by:
            return []
        result = await db.execute(
            text(
                """
                SELECT w.check_id, w.agent_id, latest.timestamp
                FROM unnest(:check_ids, :agent_ids, :since)
                    AS w(check_id, agent_id, since)
                JOIN agents a ON a.id = w.agent_id
                JOIN LATERAL (
                    SELECT r.timestamp, r.success FROM check_results r
                    WHERE r.check_id = w.check_id AND r.agent_id = w.agent_id
                        AND r.timestamp >= w.since
                            - make_interval(secs => COALESCE(a.clock_behind_seconds, 0))
                    ORDER BY r.timestamp DESC LIMIT 1
                ) latest ON NOT latest.success
                """
            ).bindparams(
                _CHECK_IDS,
                bindparam("agent_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
                bindparam("since", type_=ARRAY(DateTime(timezone=True))),
            ),
            {
                "check_ids": [check_id for check_id, _, _ in run_by],
                "agent_ids": [agent_id for _, agent_id, _ in run_by],
                "since": [since for _, _, since in run_by],
            },
        )
        return [(row.check_id, row.agent_id, row.timestamp) for row in result]

    @staticmethod
    async def results_at(
        db: AsyncSession, moments: Sequence[tuple[UUID, datetime]]
    ) -> dict[tuple[UUID, datetime], AggregateRow]:
        """The result each (check, timestamp) names: its id, http_status_code, metrics
        and error, error_kind and error_type. A check has one result at a time."""
        if not moments:
            return {}
        stamps = [stamp for _, stamp in moments]
        result = await db.execute(
            select(
                CheckResult.check_id,
                CheckResult.timestamp,
                CheckResult.id,
                CheckResult.error,
                CheckResult.error_kind,
                CheckResult.error_type,
                CheckResult.http_status_code,
                CheckResult.metrics,
            ).where(
                # The bounds let TimescaleDB skip every other chunk.
                CheckResult.timestamp >= min(stamps),
                CheckResult.timestamp <= max(stamps),
                tuple_(CheckResult.check_id, CheckResult.timestamp).in_(list(moments)),
            )
        )
        return {(row.check_id, row.timestamp): row for row in result.all()}

    @staticmethod
    async def last_successes(
        db: AsyncSession, check_ids: Sequence[UUID], since: datetime
    ) -> dict[UUID, datetime]:
        """When each of `check_ids` last succeeded, for those that did since `since`."""
        if not check_ids:
            return {}
        result = await db.execute(
            text(
                """
                SELECT wanted.check_id, newest.timestamp
                FROM unnest(:check_ids) AS wanted(check_id)
                JOIN LATERAL (
                    SELECT r.timestamp FROM check_results r
                    WHERE r.check_id = wanted.check_id
                        AND r.success AND r.timestamp >= :since
                    ORDER BY r.timestamp DESC LIMIT 1
                ) newest ON true
                """
            ).bindparams(_CHECK_IDS),
            {"check_ids": list(check_ids), "since": since},
        )
        return {row.check_id: row.timestamp for row in result}

    @staticmethod
    async def response_times(
        db: AsyncSession, *, recent_since: datetime, usual_since: datetime
    ) -> list[AggregateRow]:
        """Each check's mean response time since `recent_since` (`recent_ms`, over
        `recent_count` successful results) beside its usual one (`usual_ms`): the mean
        of its whole hours from `usual_since` to `recent_since` in which nothing
        failed, `usual_hours` of them. A failure's time is not an answer's."""
        recent = (
            select(
                CheckResult.check_id,
                func.avg(CheckResult.latency_ms).label("ms"),
                func.count(CheckResult.latency_ms).label("n"),
            )
            .where(CheckResult.timestamp >= recent_since, CheckResult.success.is_(True))
            .group_by(CheckResult.check_id)
            .subquery("recent")
        )
        results = func.sum(_HOURLY.c.check_count)
        usual = (
            select(
                _HOURLY.c.check_id,
                (
                    func.sum(_HOURLY.c.avg_latency * _HOURLY.c.check_count) / results
                ).label("ms"),
                func.count().label("hours"),
            )
            .where(
                _HOURLY.c.bucket >= usual_since,
                _HOURLY.c.bucket < recent_since - timedelta(hours=1),
                _HOURLY.c.success_rate == 100,
                _HOURLY.c.avg_latency.is_not(None),
            )
            .group_by(_HOURLY.c.check_id)
            .subquery("usual")
        )
        result = await db.execute(
            select(
                recent.c.check_id,
                recent.c.ms.label("recent_ms"),
                recent.c.n.label("recent_count"),
                usual.c.ms.label("usual_ms"),
                usual.c.hours.label("usual_hours"),
            ).join(usual, usual.c.check_id == recent.c.check_id)
        )
        return list(result.all())
