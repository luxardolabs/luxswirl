"""
Hypertable CRUD - which of LuxSwirl's tables TimescaleDB has yet to take, and their
conversion, with the rows they hold or without.
"""

from typing import NamedTuple

from sqlalchemy import TextClause, exists, func, select, table, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession


class TimeTable(NamedTuple):
    """A table that is kept in chunks of a day."""

    name: str
    # The column that says which day a row belongs to.
    time: str


CHECK_RESULTS = TimeTable("check_results", "timestamp")
AGENT_METRICS = TimeTable("agent_metrics", "timestamp")
CHECK_ARTIFACTS = TimeTable("check_artifacts", "created_at")
TIME_TABLES = (CHECK_RESULTS, AGENT_METRICS, CHECK_ARTIFACTS)

# How often PostgreSQL looks, while a statement runs, whether its client is still there:
# by itself it notices only as it answers, minutes after a conversion was cut off.
_CLIENT_LOOKED_FOR_EVERY = "1s"


def conversion(of: TimeTable, *, with_rows: bool) -> TextClause:
    """The statement that makes `of` a hypertable, where it is none yet. Without
    `with_rows`, TimescaleDB refuses a table that holds some, and changes nothing."""
    return text(
        """
        SELECT create_hypertable(
            CAST(CAST(:table AS text) AS regclass),
            CAST(:time AS name),
            if_not_exists => TRUE,
            migrate_data => :with_rows,
            chunk_time_interval => INTERVAL '1 day'
        )
        """
    ).bindparams(table=of.name, time=of.time, with_rows=with_rows)


class HypertableCRUD:
    """Statements about the tables TimescaleDB keeps in chunks.

    One is found in TimescaleDB's views by its schema and name as the catalog has them,
    never by looking up each name there: that fails where the role may not enter the
    schema of a hypertable of somebody else's.
    """

    @staticmethod
    async def not_converted(db: AsyncSession | AsyncConnection) -> list[TimeTable]:
        """The tables that are there and are no hypertable, by the catalog alone: no
        lock on any of them is waited for. For a database that has TimescaleDB."""
        names = set(
            await db.scalars(
                text(
                    """
                    SELECT name FROM unnest(CAST(:names AS text[])) AS name
                    WHERE to_regclass(name) IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM timescaledb_information.hypertables
                          WHERE (hypertable_schema, hypertable_name) = (
                              SELECT n.nspname, c.relname FROM pg_class c
                              JOIN pg_namespace n ON n.oid = c.relnamespace
                              WHERE c.oid = to_regclass(name)))
                    """
                ),
                {"names": [of.name for of in TIME_TABLES]},
            )
        )
        return [of for of in TIME_TABLES if of.name in names]

    @staticmethod
    async def has_rows(db: AsyncSession | AsyncConnection, of: TimeTable) -> bool:
        """Whether the table holds anything."""
        return bool(
            await db.scalar(select(exists(select(1).select_from(table(of.name)))))
        )

    @staticmethod
    async def size(db: AsyncSession, of: TimeTable) -> str:
        """The room the table takes with its indexes, in words (`120 MB`)."""
        return str(
            await db.scalar(
                text(
                    "SELECT pg_size_pretty(pg_total_relation_size(to_regclass(:name)))"
                ),
                {"name": of.name},
            )
        )

    @staticmethod
    async def has_hourly_aggregate(db: AsyncSession | AsyncConnection) -> bool:
        """Whether `check_results` has the aggregate that uptime is read from. For a
        database that has TimescaleDB."""
        found = await db.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM timescaledb_information.continuous_aggregates
                    WHERE view_name = 'check_results_hourly'
                      AND (hypertable_schema, hypertable_name) = (
                          SELECT n.nspname, c.relname FROM pg_class c
                          JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE c.oid = to_regclass('check_results'))
                )
                """
            )
        )
        return bool(found)

    @staticmethod
    async def results_without_hourly(db: AsyncSession) -> bool:
        """Whether `check_results` is converted and holds results, and has no aggregate:
        the server makes that as it starts. By the catalog alone."""
        found = await db.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM timescaledb_information.hypertables
                    WHERE num_chunks > 0
                      AND (hypertable_schema, hypertable_name) = (
                          SELECT n.nspname, c.relname FROM pg_class c
                          JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE c.oid = to_regclass('check_results'))
                )
                """
            )
        )
        return bool(found) and not await HypertableCRUD.has_hourly_aggregate(db)

    @staticmethod
    async def set_limits(db: AsyncSession, lock_wait: str) -> None:
        """For this transaction: no limit to how long a statement takes, `lock_wait` for
        each lock, and a statement whose client went away ends within seconds. In force
        from the next statement on."""
        await db.execute(
            select(
                func.set_config("statement_timeout", "0", True),
                func.set_config("lock_timeout", lock_wait, True),
                func.set_config(
                    "client_connection_check_interval", _CLIENT_LOOKED_FOR_EVERY, True
                ),
            )
        )

    @staticmethod
    async def hold_for_conversion(db: AsyncSession, of: TimeTable) -> None:
        """Take the locks that converting `of` needs, before any of its work: on the
        tables it refers to, which each new chunk refers to as well, then on itself."""
        referred = await db.scalar(
            text(
                """
                SELECT string_agg(DISTINCT confrelid::regclass::text, ', ')
                FROM pg_constraint
                WHERE conrelid = to_regclass(:name) AND contype = 'f'
                  AND confrelid <> conrelid
                """
            ),
            {"name": of.name},
        )
        await db.execute(
            select(
                func.set_config("luxswirl.referred", referred or "", True),
                func.set_config("luxswirl.converts", of.name, True),
            )
        )
        await db.execute(
            text(
                """
                DO $$ BEGIN
                    IF current_setting('luxswirl.referred') <> '' THEN
                        EXECUTE format('LOCK TABLE %s IN SHARE ROW EXCLUSIVE MODE',
                                       current_setting('luxswirl.referred'));
                    END IF;
                    EXECUTE format('LOCK TABLE %I IN ACCESS EXCLUSIVE MODE',
                                   current_setting('luxswirl.converts'));
                END $$
                """
            )
        )

    @staticmethod
    async def convert_with_rows(db: AsyncSession, of: TimeTable) -> None:
        """Make the table a hypertable, its rows moved into chunks."""
        await db.execute(conversion(of, with_rows=True))
