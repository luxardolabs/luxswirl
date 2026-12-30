"""
Timescale update CRUD - TimescaleDB's own version in a database, and its update.
"""

from datetime import datetime, timedelta
from typing import NamedTuple

import asyncpg
from sqlalchemy import func, make_url, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import ONLY_POSTGRES_OWN, tls_arguments

# A running server's statements queue behind one that waits for a lock, and end after 5.
_LOCK_TIMEOUT = "4s"
# Options of an address that SQLAlchemy keeps to itself.
_SQLALCHEMY_OWN = ("prepared_statement_cache_size", "prepared_statement_name_func")


class TimescaleVersions(NamedTuple):
    """The TimescaleDB a database has, and the newest that its server could give it."""

    installed: str
    available: str
    # Whether the session may bring the one to the other.
    may_update: bool


class InTheWay(NamedTuple):
    """Something under a name of the update's own."""

    # A function as an error of PostgreSQL's names it, since the update makes only some of
    # each name's: it is in the way where the error does. "" for a table, which always is.
    named: str
    # The statement that removes it.
    remove: str


class TimescaleUpdateCRUD:
    """Statements about the version of the extension."""

    @staticmethod
    async def versions(db: AsyncSession) -> TimescaleVersions | None:
        """None in a database without TimescaleDB."""
        row = (
            await db.execute(
                text(
                    """
                    SELECT e.extversion AS installed,
                           a.default_version::text AS available,
                           r.rolsuper AS may_update
                    FROM pg_extension e
                    JOIN pg_available_extensions a ON a.name = e.extname
                    JOIN pg_roles r ON r.rolname = current_user
                    WHERE e.extname = 'timescaledb' AND a.default_version IS NOT NULL
                    """
                )
            )
        ).one_or_none()
        return None if row is None else TimescaleVersions(*row)

    @staticmethod
    async def in_the_way(
        db: AsyncSession, versions: TimescaleVersions
    ) -> list[InTheWay]:
        """What somebody made under a name that the update makes itself, and can fail on.

        The names are the update script's own. The server's role can have TimescaleDB
        make a chunk of any name among TimescaleDB's own tables, and can make a function
        in the extension's schema. compose.yml asks the same as its database starts, in
        the same words (tests/install/scripts_test.sh holds them to each other).
        """
        found = await db.execute(
            text(
                r"""
                WITH script AS (
                    SELECT e.extnamespace AS home,
                           pg_read_file(format(
                               '%s/extension/timescaledb--%s--%s.sql',
                               s.setting, CAST(:installed AS text),
                               CAST(:available AS text)), true) AS body
                    FROM pg_extension e
                    JOIN pg_config s ON s.name = 'SHAREDIR'
                    WHERE e.extname = 'timescaledb'
                ), makes AS (
                    SELECT DISTINCT home, m[6] AS name,
                           upper(m[3]) IN ('FUNCTION', 'PROCEDURE', 'AGGREGATE') AS code
                    FROM script, regexp_matches(
                        body,
                        '\mCREATE\s+(OR\s+REPLACE\s+)?(UNIQUE\s+|UNLOGGED\s+)?'
                        '(TABLE|VIEW|SEQUENCE|INDEX|TYPE|FUNCTION|PROCEDURE|AGGREGATE)\s+'
                        '(IF\s+NOT\s+EXISTS\s+)?'
                        '(_timescaledb_internal\.|@extschema@\.)?(\w+)', 'gi') AS m
                ), member AS (
                    SELECT classid, objid FROM pg_depend WHERE deptype = 'e'
                )
                SELECT '', format(
                    'DROP %s _timescaledb_internal.%I;',
                    CASE c.relkind WHEN 'i' THEN 'INDEX' WHEN 'S' THEN 'SEQUENCE'
                                   WHEN 'v' THEN 'VIEW' ELSE 'TABLE' END,
                    c.relname)
                FROM pg_class c LEFT JOIN pg_index i ON i.indexrelid = c.oid
                WHERE c.relnamespace = to_regnamespace('_timescaledb_internal')
                  AND c.relname::text IN (SELECT name FROM makes WHERE NOT code)
                  AND NOT EXISTS (SELECT 1 FROM member
                                  WHERE classid = 'pg_class'::regclass
                                    AND objid = COALESCE(i.indrelid, c.oid))
                UNION ALL
                SELECT replace(p.oid::regprocedure::text,
                               p.pronamespace::regnamespace::text || '.', ''),
                    -- Somebody named its arguments' types too, and a person types this:
                    -- where those are more than words, what lists it, with its owner.
                    CASE WHEN p.oid::regprocedure::text ~ '^[A-Za-z0-9_., ()[\]]+$'
                    THEN format('DROP ROUTINE %s;', p.oid::regprocedure)
                    ELSE format('\df+ %s.%I', p.pronamespace::regnamespace, p.proname)
                END
                FROM pg_proc p
                JOIN makes m
                  ON m.code AND m.name = p.proname::text AND m.home = p.pronamespace
                WHERE NOT EXISTS (SELECT 1 FROM member
                                  WHERE classid = 'pg_proc'::regclass AND objid = p.oid)
                """
            ),
            {"installed": versions.installed, "available": versions.available},
        )
        return [InTheWay(*row) for row in found]

    @staticmethod
    async def update(url: str) -> None:
        """Bring the extension to the version its server has, in one transaction of its
        own.

        TimescaleDB takes this as a session's first statement alone: any other loads the
        version there is. SQLAlchemy asks the server a few things as it connects, so the
        connection is the driver's own.
        """
        address = make_url(url)
        # As the server's own connections read the address: its options are SQLAlchemy's
        # (`?ssl=`), and the driver would take each for a setting of the database's.
        _, given = address.get_dialect()().create_connect_args(address)
        for own in _SQLALCHEMY_OWN:
            given.pop(own, None)
        connection = await asyncpg.connect(
            **{**given, **tls_arguments()},
            server_settings={
                "lock_timeout": _LOCK_TIMEOUT,
                "search_path": ONLY_POSTGRES_OWN,
            },
        )
        try:
            await connection.execute("ALTER EXTENSION timescaledb UPDATE")
        finally:
            await connection.close()

    @staticmethod
    async def alter_job(
        db: AsyncSession, job: int, next_start: datetime | None = None
    ) -> None:
        """TimescaleDB's own `alter_job`, which has its scheduler read the job again.

        Called with every argument, each of its type: the server's role may make
        functions in the schema this one is in, and a call that names fewer finds one of
        those that takes just these. A superuser would run it with every right.
        """
        for name, value in (
            ("job", str(job)),
            ("next_start", next_start.isoformat() if next_start else ""),
        ):
            await db.execute(select(func.set_config(f"luxswirl.{name}", value, True)))
        await db.execute(
            text(
                """
                DO $$
                DECLARE call text;
                BEGIN
                    SELECT format('SELECT %I.%I(%s)', n.nspname, p.proname, string_agg(
                        format('CAST(%s AS %s)',
                               CASE p.proargnames[a.place]
                                   WHEN 'job_id' THEN
                                       quote_literal(current_setting('luxswirl.job'))
                                   WHEN 'next_start' THEN quote_nullable(
                                       NULLIF(current_setting('luxswirl.next_start'), ''))
                                   ELSE COALESCE(
                                       pg_get_function_arg_default(p.oid, a.place::int),
                                       'NULL')
                               END,
                               format_type(a.type, NULL)),
                        ', ' ORDER BY a.place))
                    INTO STRICT call
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    JOIN pg_depend d ON d.classid = 'pg_catalog.pg_proc'::regclass
                                    AND d.objid = p.oid AND d.deptype = 'e'
                    JOIN pg_extension e
                      ON d.refclassid = 'pg_catalog.pg_extension'::regclass
                     AND e.oid = d.refobjid
                    CROSS JOIN LATERAL unnest(p.proargtypes)
                        WITH ORDINALITY AS a(type, place)
                    WHERE e.extname = 'timescaledb' AND p.proname = 'alter_job'
                    GROUP BY n.nspname, p.oid, p.proname;
                    EXECUTE call;
                END $$
                """
            )
        )

    @staticmethod
    async def end_other_sessions(db: AsyncSession, keep: int | None) -> int:
        """End the database's other client sessions, each of which has the version from
        before loaded and gets an error for every statement; how many. A server connects
        again by itself. The one whose process id is `keep` is left: it holds a lock, and
        asks nothing more."""
        ended = await db.scalars(
            text(
                """
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname = current_database() AND pid <> pg_backend_pid()
                  AND pid IS DISTINCT FROM CAST(:keep AS integer)
                  AND backend_type = 'client backend'
                """
            ),
            {"keep": keep},
        )
        return len(ended.all())

    @staticmethod
    async def run_failed_policies_soon(db: AsyncSession, within: timedelta) -> int:
        """Have each policy of this role's that failed when it last ran run again
        `within`; how many.
        By itself TimescaleDB waits longer after each failure, for days in the end."""
        jobs = await db.execute(
            text(
                """
                SELECT j.job_id, now() + CAST(:within AS interval) AS next_start
                FROM timescaledb_information.jobs j
                JOIN timescaledb_information.job_stats s ON s.job_id = j.job_id
                WHERE j.job_id >= 1000 AND j.scheduled
                  AND pg_has_role(j.owner::oid, 'MEMBER')
                  AND s.last_run_status = 'Failed'
                  AND s.next_start > now() + CAST(:within AS interval)
                """
            ),
            {"within": within},
        )
        due = jobs.all()
        for job in due:
            await TimescaleUpdateCRUD.alter_job(db, job.job_id, job.next_start)
        return len(due)
