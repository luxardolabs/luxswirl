"""Statement figures CRUD - reads of the pg_stat_statements extension.

The extension holds the statements of every database of the server. Everything here is
about the current one alone.
"""

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import (
    BigInteger,
    DateTime,
    Float,
    ScalarSelect,
    Text,
    cast,
    column,
    func,
    select,
    table,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import StatementSort

# A generated statement can be megabytes long.
_TEXT_LENGTH = 10_000


class StatementSupport(NamedTuple):
    """What the database has of pg_stat_statements, and what the server's role may do."""

    # The server loaded the module as it started.
    loaded: bool
    # The extension's version and schema here; None where it was never created.
    version: str | None
    schema: str | None
    may_reset: bool
    # Else another role's statements come without their text.
    reads_all: bool
    may_read_files: bool


class CountedStatement(NamedTuple):
    """One statement's figures. The text is as the database keeps it, secrets included."""

    query: str | None
    calls: int
    total_ms: float
    rows: int


class CountedSince(NamedTuple):
    """The server's word on its figures, every database's together."""

    reset_at: datetime
    # How often it made room by dropping the statements that ran least.
    dropped: int


def _this_database() -> ScalarSelect[int]:
    databases = table("pg_database", column("oid"), column("datname"))
    return (
        select(databases.c.oid)
        .where(databases.c.datname == func.current_database())
        .scalar_subquery()
    )


class StatementStatsCRUD:
    """Queries on pg_stat_statements."""

    @staticmethod
    async def support(db: AsyncSession) -> StatementSupport:
        """What is there. Asks the catalogue alone, so it fails nowhere."""
        row = (
            await db.execute(
                text(
                    """
                    SELECT
                        EXISTS (
                            SELECT 1 FROM pg_settings
                            WHERE name = 'pg_stat_statements.max'
                        ) AS loaded,
                        e.extversion AS version,
                        n.nspname::text AS schema,
                        COALESCE((
                            SELECT bool_and(has_function_privilege(p.oid, 'EXECUTE'))
                            FROM pg_proc p
                            WHERE p.pronamespace = n.oid
                              AND p.proname = 'pg_stat_statements_reset'
                        ), false) AS may_reset,
                        pg_has_role('pg_read_all_stats', 'USAGE') AS reads_all,
                        has_function_privilege('pg_stat_file(text, boolean)', 'EXECUTE')
                            AS may_read_files
                    FROM (SELECT 1) AS one
                    LEFT JOIN pg_extension e ON e.extname = 'pg_stat_statements'
                    LEFT JOIN pg_namespace n ON n.oid = e.extnamespace
                    """
                )
            )
        ).one()
        return StatementSupport(*row)

    @staticmethod
    async def slowest(
        db: AsyncSession, support: StatementSupport, sort: StatementSort, limit: int
    ) -> list[CountedStatement]:
        """The `limit` statements first by `sort`, each once whoever ran it. Those of a
        role whose statements this one may not read come without a number, as one."""
        figures = table(
            "pg_stat_statements",
            column("dbid"),
            column("queryid"),
            column("query", Text()),
            column("calls", BigInteger()),
            column("total_exec_time", Float()),
            column("rows", BigInteger()),
            schema=support.schema,
        )
        calls = func.sum(figures.c.calls)
        total = func.sum(figures.c.total_exec_time)
        order = total if sort is StatementSort.TOTAL else total / calls
        result = await db.execute(
            select(
                func.left(func.min(figures.c.query), _TEXT_LENGTH),
                cast(calls, BigInteger()),
                total,
                cast(func.sum(figures.c.rows), BigInteger()),
            )
            .where(figures.c.dbid == _this_database())
            .group_by(figures.c.queryid)
            .having(calls > 0)
            .order_by(order.desc())
            .limit(limit)
        )
        return [CountedStatement(*row) for row in result.all()]

    @staticmethod
    async def counted_since(
        db: AsyncSession, support: StatementSupport
    ) -> CountedSince:
        """Since when the server counts, and what it had no room for."""
        info = table(
            "pg_stat_statements_info",
            column("stats_reset", DateTime(timezone=True)),
            column("dealloc", BigInteger()),
            schema=support.schema,
        )
        row = (await db.execute(select(info.c.stats_reset, info.c.dealloc))).one()
        return CountedSince(*row)

    @staticmethod
    async def database_made_at(db: AsyncSession) -> datetime | None:
        """When this database was made, a restore included: PostgreSQL writes its
        PG_VERSION file then and never again. None where it has a tablespace of its own."""
        made: datetime | None = await db.scalar(
            text(
                "SELECT (pg_stat_file('base/' || oid || '/PG_VERSION', true)).modification "
                "FROM pg_database WHERE datname = current_database()"
            )
        )
        return made

    @staticmethod
    async def reset(db: AsyncSession, support: StatementSupport) -> datetime:
        """Drop this database's figures; when, by the database's clock. No rollback
        brings them back."""
        clock = func.clock_timestamp(type_=DateTime(timezone=True))
        at = (await db.execute(select(clock))).scalar_one()
        # The function is found by the search path, which PostgreSQL quotes the schema for:
        # SQLAlchemy leaves a function's schema as it is, and one can be named in capitals
        # or as a keyword is.
        path = func.current_setting("search_path", type_=Text())
        before = (await db.execute(select(path))).scalar_one()
        schema = func.quote_ident(support.schema)
        await db.execute(select(func.set_config("search_path", schema, True)))
        await db.execute(select(func.pg_stat_statements_reset(0, _this_database(), 0)))
        await db.execute(select(func.set_config("search_path", before, True)))
        return at
