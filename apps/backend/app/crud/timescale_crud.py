"""
Timescale CRUD - raw SQL/DDL queries for TimescaleDB management.

Every caller value is a BOUND parameter: a hypertable name is cast to
`regclass` (so it must name an existing relation), day counts are bound as
intervals, and hour counts and bucket widths become intervals in SQL. Nothing a caller passes is spliced into
the statement text.
"""

from datetime import datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import Interval, cast, func, literal, null, select, text
from sqlalchemy.dialects.postgresql import REGCLASS
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import Cast

from app.models.check_result_model import CheckResult

# The first key of the two-key advisory lock that keeps writers of the TimescaleDB
# policies one at a time, across server processes. Any fixed number no other
# advisory lock uses.
_POLICIES_LOCK_CLASS = 1_826_301_570


class RetentionInForce(NamedTuple):
    """A relation's retention policy, by the database's clock."""

    now: datetime
    # Every chunk that ended by here may be dropped.
    cutoff: datetime


class RefreshPolicy(NamedTuple):
    """A continuous aggregate's refresh policy, by its TimescaleDB job number: it covers `start_offset` ago to
    `end_offset` ago at each run."""

    number: int
    start_offset: timedelta | None
    end_offset: timedelta | None


def _relation(name: str) -> Cast[Any]:
    """`name` as a bound value cast to regclass: it must name an existing relation."""
    return cast(literal(name), REGCLASS)


class TimescaleCRUD:
    """Database queries for TimescaleDB administration and metrics."""

    @staticmethod
    async def remove_retention_policy(db: AsyncSession, hypertable_name: str) -> None:
        await db.execute(
            select(func.remove_retention_policy(_relation(hypertable_name), True))
        )

    @staticmethod
    async def add_retention_policy(
        db: AsyncSession, hypertable_name: str, retention_days: int
    ) -> None:
        await db.execute(
            select(
                func.add_retention_policy(
                    _relation(hypertable_name), timedelta(days=retention_days), True
                )
            )
        )

    @staticmethod
    async def add_retention_policy_from(
        db: AsyncSession, hypertable_name: str, retention_days: int, wait: timedelta
    ) -> None:
        """`add_retention_policy`, with the policy's first run `wait` from now."""
        default_schedule = cast(null(), Interval)
        await db.execute(
            select(
                func.add_retention_policy(
                    _relation(hypertable_name),
                    timedelta(days=retention_days),
                    True,
                    default_schedule,
                    func.now() + wait,
                )
            )
        )

    @staticmethod
    async def has_timescaledb(db: AsyncSession) -> bool:
        """Whether the database runs the TimescaleDB extension."""
        result = await db.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_extension "
                "WHERE extname = 'timescaledb')"
            )
        )
        return bool(result.scalar_one())

    @staticmethod
    async def hold_policies(db: AsyncSession) -> None:
        """Hold the policies to the end of the transaction, so two changes of them
        never judge each other's half-made state."""
        await db.execute(select(func.pg_advisory_xact_lock(_POLICIES_LOCK_CLASS, 0)))

    @staticmethod
    async def get_retention_in_force(
        db: AsyncSession, relation: str
    ) -> RetentionInForce | None:
        """`relation`'s retention policy (a hypertable or a continuous aggregate),
        None when it has none."""
        row = (
            await db.execute(
                text(
                    """
                    SELECT now(), now() - CAST(j.config->>'drop_after' AS interval)
                    FROM timescaledb_information.jobs j
                    LEFT JOIN timescaledb_information.continuous_aggregates a
                      ON j.hypertable_name = a.materialization_hypertable_name
                    WHERE j.proc_name = 'policy_retention'
                      AND coalesce(a.view_name, j.hypertable_name) = :relation
                      AND j.config->>'drop_after' IS NOT NULL
                    """
                ),
                {"relation": relation},
            )
        ).one_or_none()
        return None if row is None else RetentionInForce(row[0], row[1])

    @staticmethod
    async def get_refresh_policy(
        db: AsyncSession, aggregate: str
    ) -> RefreshPolicy | None:
        """The aggregate's refresh policy, None when it has none."""
        row = (
            await db.execute(
                text(
                    """
                    SELECT j.job_id,
                           CAST(j.config->>'start_offset' AS interval),
                           CAST(j.config->>'end_offset' AS interval)
                    FROM timescaledb_information.jobs j
                    LEFT JOIN timescaledb_information.continuous_aggregates a
                      ON j.hypertable_name = a.materialization_hypertable_name
                    WHERE j.proc_name = 'policy_refresh_continuous_aggregate'
                      AND coalesce(a.view_name, j.hypertable_name) = :aggregate
                    """
                ),
                {"aggregate": aggregate},
            )
        ).one_or_none()
        return None if row is None else RefreshPolicy(row[0], row[1], row[2])

    @staticmethod
    async def set_refresh_window(
        db: AsyncSession, number: int, start_offset: timedelta, end_offset: timedelta
    ) -> None:
        """Change what refresh policy `number` covers; its schedule stays."""
        await db.execute(
            text(
                """
                SELECT alter_job(
                    job_id,
                    config => config || jsonb_build_object(
                        'start_offset', CAST(CAST(:start_offset AS interval) AS text),
                        'end_offset', CAST(CAST(:end_offset AS interval) AS text)
                    )
                )
                FROM timescaledb_information.jobs
                WHERE job_id = :number
                """
            ),
            {"number": number, "start_offset": start_offset, "end_offset": end_offset},
        )

    @staticmethod
    async def get_results_chunk_start(
        db: AsyncSession, moment: datetime
    ) -> datetime | None:
        """The start of the `check_results` chunk that holds `moment`, if there is
        one: a chunk is dropped whole, so it is there from its start."""
        result = await db.execute(
            text(
                """
                SELECT max(range_start) FROM timescaledb_information.chunks
                WHERE hypertable_name = 'check_results'
                  AND range_start <= :moment AND range_end > :moment
                """
            ),
            {"moment": moment},
        )
        start: datetime | None = result.scalar_one()
        return start

    @staticmethod
    async def get_oldest_results_chunk_start(db: AsyncSession) -> datetime | None:
        """The start of the oldest `check_results` chunk, None when it has none."""
        result = await db.execute(
            text(
                "SELECT min(range_start) FROM timescaledb_information.chunks "
                "WHERE hypertable_name = 'check_results'"
            )
        )
        start: datetime | None = result.scalar_one()
        return start

    @staticmethod
    async def get_hours_without_bucket(
        db: AsyncSession, since: datetime, until: datetime
    ) -> list[datetime]:
        """The whole hours from `since` to before `until` that
        `check_results_hourly` holds no row for, in order."""
        result = await db.execute(
            text(
                """
                SELECT h FROM generate_series(
                    CAST(:since AS timestamptz),
                    CAST(:until AS timestamptz) - INTERVAL '1 hour',
                    INTERVAL '1 hour'
                ) AS h
                WHERE NOT EXISTS (
                    SELECT 1 FROM check_results_hourly a WHERE a.bucket = h
                )
                ORDER BY h
                """
            ),
            {"since": since, "until": until},
        )
        return list(result.scalars())

    @staticmethod
    async def get_results_span(
        db: AsyncSession, since: datetime, until: datetime
    ) -> tuple[datetime, datetime] | None:
        """The oldest and newest result from `since` to before `until`, or None."""
        row = (
            await db.execute(
                select(
                    func.min(CheckResult.timestamp), func.max(CheckResult.timestamp)
                ).where(CheckResult.timestamp >= since, CheckResult.timestamp < until)
            )
        ).one()
        return None if row[0] is None else (row[0], row[1])

    @staticmethod
    async def remove_compression_policy(db: AsyncSession, hypertable_name: str) -> None:
        await db.execute(
            select(func.remove_compression_policy(_relation(hypertable_name), True))
        )

    @staticmethod
    async def add_compression_policy(
        db: AsyncSession, hypertable_name: str, compress_after_days: int
    ) -> None:
        await db.execute(
            select(
                func.add_compression_policy(
                    _relation(hypertable_name),
                    timedelta(days=compress_after_days),
                    True,
                )
            )
        )

    @staticmethod
    async def get_database_size(db: AsyncSession) -> tuple[int, str] | None:
        """Returns (total_bytes, total_pretty) or None."""
        result = await db.execute(
            text(
                """
                SELECT
                    pg_database_size(current_database()) as total_bytes,
                    pg_size_pretty(pg_database_size(current_database())) as total_pretty
                """
            )
        )
        row = result.fetchone()
        if row is None:
            return None
        return (row[0], row[1])

    @staticmethod
    async def get_hypertable_stats(
        db: AsyncSession,
    ) -> list[tuple[str, bool, int, str | None]]:
        """Returns rows of (name, compression_enabled, num_chunks, total_size_pretty)."""
        result = await db.execute(
            text(
                """
                SELECT
                    h.hypertable_name,
                    h.compression_enabled,
                    h.num_chunks,
                    pg_size_pretty(
                        (SELECT SUM(pg_total_relation_size(format('%I.%I', chunk_schema, chunk_name)))
                         FROM timescaledb_information.chunks
                         WHERE hypertable_name = h.hypertable_name)
                    ) as total_size
                FROM timescaledb_information.hypertables h
                WHERE hypertable_schema = 'public'
                ORDER BY hypertable_name
                """
            )
        )
        return [(name, enabled, chunks, size) for name, enabled, chunks, size in result]

    @staticmethod
    async def get_compression_stats_for_check_results(
        db: AsyncSession,
    ) -> tuple[int, int, int] | None:
        """Returns (total_chunks, compressed_chunks, uncompressed_chunks) or None."""
        result = await db.execute(
            text(
                """
                SELECT
                    COUNT(*) as total_chunks,
                    COUNT(*) FILTER (WHERE is_compressed) as compressed_chunks,
                    COUNT(*) FILTER (WHERE NOT is_compressed) as uncompressed_chunks
                FROM timescaledb_information.chunks
                WHERE hypertable_name = 'check_results'
                """
            )
        )
        row = result.fetchone()
        if row is None:
            return None
        return (row[0], row[1], row[2])

    @staticmethod
    async def get_retention_policies(db: AsyncSession) -> list[tuple[str, str]]:
        """Returns rows of (hypertable_name, drop_after)."""
        result = await db.execute(
            text(
                """
                SELECT
                    hypertable_name,
                    config->>'drop_after' as drop_after
                FROM timescaledb_information.jobs
                WHERE proc_name = 'policy_retention'
                ORDER BY hypertable_name
                """
            )
        )
        return [(row[0], row[1]) for row in result.fetchall()]

    @staticmethod
    async def get_table_row_counts(
        db: AsyncSession,
    ) -> list[tuple[str, int, datetime | None, datetime | None, int, str]]:
        """Returns rows of (table_name, row_count, oldest, newest, size_bytes, size_pretty)."""
        result = await db.execute(
            text(
                """
                SELECT
                    'check_results' as table_name,
                    approximate_row_count('check_results') as row_count,
                    (SELECT MIN(timestamp) FROM check_results) as oldest_record,
                    (SELECT MAX(timestamp) FROM check_results) as newest_record,
                    pg_total_relation_size('check_results') as size_bytes,
                    pg_size_pretty(pg_total_relation_size('check_results')) as size_pretty
                UNION ALL
                SELECT
                    'checks' as table_name,
                    approximate_row_count('checks') as row_count,
                    NULL as oldest_record,
                    NULL as newest_record,
                    pg_total_relation_size('checks') as size_bytes,
                    pg_size_pretty(pg_total_relation_size('checks')) as size_pretty
                UNION ALL
                SELECT
                    'agents' as table_name,
                    approximate_row_count('agents') as row_count,
                    NULL as oldest_record,
                    NULL as newest_record,
                    pg_total_relation_size('agents') as size_bytes,
                    pg_size_pretty(pg_total_relation_size('agents')) as size_pretty
                UNION ALL
                SELECT
                    'check_artifacts' as table_name,
                    approximate_row_count('check_artifacts') as row_count,
                    (SELECT MIN(created_at) FROM check_artifacts) as oldest_record,
                    (SELECT MAX(created_at) FROM check_artifacts) as newest_record,
                    pg_total_relation_size('check_artifacts') as size_bytes,
                    pg_size_pretty(pg_total_relation_size('check_artifacts')) as size_pretty
                UNION ALL
                SELECT
                    'latest_pass_artifacts' as table_name,
                    approximate_row_count('latest_pass_artifacts') as row_count,
                    (SELECT MIN(created_at) FROM latest_pass_artifacts) as oldest_record,
                    (SELECT MAX(created_at) FROM latest_pass_artifacts) as newest_record,
                    pg_total_relation_size('latest_pass_artifacts') as size_bytes,
                    pg_size_pretty(pg_total_relation_size('latest_pass_artifacts')) as size_pretty
                """
            )
        )
        return [
            (table, rows, oldest, newest, size, pretty)
            for table, rows, oldest, newest, size, pretty in result
        ]

    @staticmethod
    async def get_daily_growth(db: AsyncSession, days: int) -> list[tuple[str, int]]:
        """Returns (date_str, row_count) per day for the last N days, newest first."""
        day = func.date(CheckResult.timestamp)
        result = await db.execute(
            select(day, func.count())
            .where(CheckResult.timestamp >= func.now() - timedelta(days=days))
            .group_by(day)
            .order_by(day.desc())
        )
        return [(str(on), count) for on, count in result]

    @staticmethod
    async def get_avg_row_sizes(
        db: AsyncSession,
    ) -> tuple[float | None, float | None, float | None]:
        """Returns (check_result_bytes, check_bytes, agent_metric_bytes) averages."""
        result = await db.execute(
            text(
                """
                SELECT
                    hypertable_size('check_results')::numeric / NULLIF(approximate_row_count('check_results'), 0) as check_result_bytes,
                    pg_total_relation_size('checks')::numeric / NULLIF((SELECT COUNT(*) FROM checks), 0) as check_bytes,
                    hypertable_size('agent_metrics')::numeric / NULLIF(approximate_row_count('agent_metrics'), 0) as agent_metric_bytes
                """
            )
        )
        row = result.fetchone()
        if row is None:
            return (None, None, None)
        return (
            float(row[0]) if row[0] is not None else None,
            float(row[1]) if row[1] is not None else None,
            float(row[2]) if row[2] is not None else None,
        )

    @staticmethod
    async def get_growth_buckets(
        db: AsyncSession, bucket: str, hours: int
    ) -> list[tuple[datetime, int, int, int, int]]:
        """Returns time-bucketed (timestamp, result_count, artifact_bytes, check_count, agent_metric_count)."""
        result = await db.execute(
            text(
                """
                WITH results_bucketed AS (
                    SELECT time_bucket(CAST(CAST(:bucket AS text) AS interval), timestamp) as bucket, COUNT(*) as count
                    FROM check_results WHERE timestamp >= NOW() - make_interval(hours => :hours)
                    GROUP BY bucket
                ),
                artifacts_bucketed AS (
                    SELECT time_bucket(CAST(CAST(:bucket AS text) AS interval), created_at) as bucket, COALESCE(SUM(size_bytes), 0) as bytes
                    FROM check_artifacts WHERE created_at >= NOW() - make_interval(hours => :hours)
                    GROUP BY bucket
                ),
                checks_bucketed AS (
                    SELECT time_bucket(CAST(CAST(:bucket AS text) AS interval), created_at) as bucket, COUNT(*) as count
                    FROM checks WHERE created_at >= NOW() - make_interval(hours => :hours)
                    GROUP BY bucket
                ),
                agent_metrics_bucketed AS (
                    SELECT time_bucket(CAST(CAST(:bucket AS text) AS interval), timestamp) as bucket, COUNT(*) as count
                    FROM agent_metrics WHERE timestamp >= NOW() - make_interval(hours => :hours)
                    GROUP BY bucket
                )
                SELECT
                    COALESCE(r.bucket, a.bucket, c.bucket, am.bucket) as time_bucket,
                    COALESCE(r.count, 0) as result_count,
                    COALESCE(a.bytes, 0) as artifact_bytes,
                    COALESCE(c.count, 0) as check_count,
                    COALESCE(am.count, 0) as agent_metric_count
                FROM results_bucketed r
                FULL OUTER JOIN artifacts_bucketed a ON r.bucket = a.bucket
                FULL OUTER JOIN checks_bucketed c ON COALESCE(r.bucket, a.bucket) = c.bucket
                FULL OUTER JOIN agent_metrics_bucketed am ON COALESCE(r.bucket, a.bucket, c.bucket) = am.bucket
                ORDER BY time_bucket ASC
                """
            ),
            {"bucket": bucket, "hours": hours},
        )
        return [
            (bucket_at, results, artifact_bytes, checks, agent_metrics)
            for bucket_at, results, artifact_bytes, checks, agent_metrics in result
        ]
