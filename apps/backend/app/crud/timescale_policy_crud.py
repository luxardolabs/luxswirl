"""
Timescale policy CRUD - how TimescaleDB's policies on LuxSwirl's tables go.

Read from TimescaleDB's own views alone, and only where they are there and may be read.
"""

from collections.abc import Collection

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.timescale_policy_schema import FailingPolicy

_VIEWS = ("jobs", "job_stats", "job_errors", "continuous_aggregates")
_LOCK_NOT_AVAILABLE = "55P03"


class TimescalePolicyCRUD:
    """Database queries for the policies' runs."""

    @staticmethod
    async def can_be_read(db: AsyncSession) -> bool:
        """Whether the database has every view asked below, and lets this role read it."""
        found = await db.scalar(
            text(
                """
                SELECT count(*) FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'timescaledb_information' AND c.relname IN :views
                  AND has_schema_privilege(n.oid, 'USAGE')
                  AND has_table_privilege(c.oid, 'SELECT')
                """
            ).bindparams(bindparam("views", expanding=True)),
            {"views": _VIEWS},
        )
        return bool(found == len(_VIEWS))

    @staticmethod
    async def failing(
        db: AsyncSession,
        procs: Collection[str],
        relations: Collection[str],
        *,
        most: int,
    ) -> list[FailingPolicy]:
        """The policies that are on and failed since they last succeeded, with their
        newest failures since, at most `most` of each."""
        rows = await db.execute(
            text(
                """
                SELECT j.proc_name::text, r.relation, e.failures, e.since, e.error,
                       COALESCE(e.code = :lock_not_available, false),
                       clock_timestamp() - e.since
                FROM timescaledb_information.job_stats s
                JOIN timescaledb_information.jobs j ON j.job_id = s.job_id
                LEFT JOIN timescaledb_information.continuous_aggregates a
                  ON (a.materialization_hypertable_schema,
                      a.materialization_hypertable_name)
                   = (j.hypertable_schema, j.hypertable_name)
                CROSS JOIN LATERAL (
                    SELECT COALESCE(a.view_name, j.hypertable_name)::text AS relation
                ) r
                CROSS JOIN LATERAL (
                    SELECT count(*) AS failures, min(f.start_time) AS since,
                           (array_agg(f.err_message ORDER BY f.start_time DESC))[1]
                               AS error,
                           (array_agg(f.sqlerrcode ORDER BY f.start_time DESC))[1]
                               AS code
                    FROM (
                        SELECT x.start_time, x.err_message, x.sqlerrcode
                        FROM timescaledb_information.job_errors x
                        WHERE x.job_id = s.job_id
                          AND x.start_time
                              > COALESCE(s.last_successful_finish, '-infinity')
                        ORDER BY x.start_time DESC
                        LIMIT :most
                    ) f
                ) e
                WHERE j.scheduled AND s.total_failures > 0 AND e.failures > 0
                  AND j.proc_name IN :procs AND r.relation IN :relations
                ORDER BY 1, 2
                """
            ).bindparams(
                bindparam("procs", expanding=True),
                bindparam("relations", expanding=True),
            ),
            {
                "procs": tuple(procs),
                "relations": tuple(relations),
                "most": most,
                "lock_not_available": _LOCK_NOT_AVAILABLE,
            },
        )
        return [FailingPolicy(*row) for row in rows]
