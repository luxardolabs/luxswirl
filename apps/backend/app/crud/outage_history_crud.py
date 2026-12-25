"""Outage history CRUD - when checks failed, for how long, and how fast they answer."""

from collections.abc import Sequence
from datetime import datetime, timedelta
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
)

_CHECK_IDS = bindparam("check_ids", type_=ARRAY(PG_UUID(as_uuid=True)))

# Each run of failures since :since: a check's own results in order, or, for a
# replicate check, each agent's, since every agent speaks for itself. A run ends at the
# next success. Only the checks that failed in the window are read.
_RUNS = """
    WITH failing AS (
        SELECT DISTINCT check_id FROM check_results
        WHERE timestamp >= :since AND NOT success
    ),
    results AS (
        SELECT
            r.check_id,
            CASE WHEN c.assignment_mode = 'replicate' THEN r.agent_id END AS agent_id,
            r.timestamp,
            r.success,
            r.id
        FROM check_results r
        JOIN failing f ON f.check_id = r.check_id
        JOIN checks c ON c.id = r.check_id
        WHERE r.timestamp >= :since
    ),
    numbered AS (
        SELECT
            *,
            COUNT(*) FILTER (WHERE success) OVER in_order AS run,
            ROW_NUMBER() OVER in_order AS place
        FROM results
        WINDOW in_order AS (
            PARTITION BY check_id, agent_id ORDER BY timestamp, id
        )
    ),
    runs AS (
        SELECT
            check_id,
            agent_id,
            MIN(timestamp) FILTER (WHERE NOT success) AS started_at,
            MAX(timestamp) FILTER (WHERE NOT success) AS last_failed_at,
            COUNT(*) FILTER (WHERE NOT success) AS failures,
            BOOL_OR(place = 1 AND NOT success) AS from_the_start,
            LEAD(MIN(timestamp)) OVER (
                PARTITION BY check_id, agent_id ORDER BY run
            ) AS ended_at
        FROM numbered
        GROUP BY check_id, agent_id, run
    )
"""


class OutageHistoryCRUD:
    """Reads checks' runs of failures and their usual response times."""

    @staticmethod
    async def failure_runs(
        db: AsyncSession, since: datetime, *, limit: int
    ) -> list[AggregateRow]:
        """The newest `limit` runs of failures since `since`, newest first: check_id,
        agent_id (a replicate check's; None otherwise), started_at, last_failed_at,
        failures, ended_at (the next success, None when there is none yet),
        began_earlier (the result before the window failed too), and the newest
        failure's error, error_kind and metrics."""
        result = await db.execute(
            text(
                _RUNS
                + """
                SELECT
                    runs.*,
                    runs.from_the_start AND COALESCE((
                        SELECT NOT p.success FROM check_results p
                        WHERE p.check_id = runs.check_id
                            AND (runs.agent_id IS NULL OR p.agent_id = runs.agent_id)
                            AND p.timestamp < :since
                            AND p.timestamp >= CAST(:since AS timestamptz)
                                - INTERVAL '1 day'
                        ORDER BY p.timestamp DESC LIMIT 1
                    ), false) AS began_earlier,
                    newest.error,
                    newest.error_kind,
                    newest.metrics
                FROM runs
                LEFT JOIN LATERAL (
                    SELECT n.error, n.error_kind, n.metrics FROM check_results n
                    WHERE n.check_id = runs.check_id
                        AND n.timestamp = runs.last_failed_at
                        AND NOT n.success
                    LIMIT 1
                ) newest ON true
                WHERE runs.failures > 0
                ORDER BY runs.started_at DESC, runs.check_id
                LIMIT :limit
                """
            ),
            {"since": since, "limit": limit},
        )
        return list(result.all())

    @staticmethod
    async def run_counts(db: AsyncSession, since: datetime) -> dict[UUID, int]:
        """How many runs of failures each check that failed since `since` had: a
        replicate check's, the most any one agent saw."""
        result = await db.execute(
            text(
                _RUNS
                + """
                SELECT check_id, MAX(seen) AS seen
                FROM (
                    SELECT check_id, agent_id, COUNT(*) AS seen
                    FROM runs WHERE failures > 0
                    GROUP BY check_id, agent_id
                ) by_agent
                GROUP BY check_id
                """
            ),
            {"since": since},
        )
        return {row.check_id: row.seen for row in result}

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
        of its whole hours from `usual_since` to `recent_since`, over `usual_hours`."""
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
