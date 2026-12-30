"""The database role the server signs in as: made, given its rights, and made the owner of
LuxSwirl's own tables, by the database's superuser.

Statements that name a role or a table take no bind parameter: PostgreSQL writes each of
those here itself (`format('%I')`), from values bound to the query that asks for it.
"""

from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Boolean, Text, cast, column, func, literal, select, table, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.timescale_update_crud import TimescaleUpdateCRUD
from app.shared.logger import get_logger

logger = get_logger("luxswirl.crud.database_role")

# What a role may be asked to do on its own tables and nothing else: no superuser, no other
# databases or roles, no files and no programs of the database's machine. And what would
# keep the server out: a role made by hand can have an end, or a limit.
_ATTRIBUTES = (
    "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS "
    "CONNECTION LIMIT -1 VALID UNTIL 'infinity'"
)

_ROLES = table(
    "pg_roles", column("oid"), column("rolname", Text()), column("rolsuper", Boolean())
)
_MEMBERSHIPS = table(
    "pg_auth_members", column("roleid"), column("member"), column("grantor")
)


class Place(NamedTuple):
    """Where a session is: two addresses name one database when these agree."""

    # The instant: PostgreSQL writes it out in each session's own time zone.
    server_started: datetime
    database: str
    schema: str


class SignedInAs(NamedTuple):
    """Who a session is, and where."""

    role: str
    superuser: bool
    place: Place


class DatabaseRoleCRUD:
    """Statements the database's superuser runs for the server's role."""

    @staticmethod
    async def signed_in_as(db: AsyncSession) -> SignedInAs:
        """The session's own role, and its server, database and schema."""
        row = (
            await db.execute(
                text(
                    "SELECT current_user::text AS role, r.rolsuper AS superuser, "
                    "pg_postmaster_start_time() AS started, "
                    "current_database()::text AS database, "
                    "COALESCE(current_schema()::text, '') AS schema "
                    "FROM pg_roles r WHERE r.rolname = current_user"
                )
            )
        ).one()
        return SignedInAs(
            row.role, row.superuser, Place(row.started, row.database, row.schema)
        )

    @staticmethod
    async def find_only_postgres_own(db: AsyncSession) -> None:
        """Look up functions, operators and types among PostgreSQL's own alone. The role
        may make some in LuxSwirl's schema, and a superuser who found one of those in
        place of PostgreSQL's would run it with every right."""
        await db.execute(text("SET search_path = pg_catalog, pg_temp"))

    @staticmethod
    async def is_superuser(db: AsyncSession, role: str) -> bool | None:
        """Whether that role is a superuser; None where there is no such role."""
        found: bool | None = await db.scalar(
            select(_ROLES.c.rolsuper).where(_ROLES.c.rolname == role)
        )
        return found

    @staticmethod
    async def _run(db: AsyncSession, statement: str) -> None:
        # Not text(): a name can hold a colon, which would be read as a parameter.
        await (await db.connection()).exec_driver_sql(statement)

    @staticmethod
    async def write_role(db: AsyncSession, role: str, verifier: str) -> None:
        """Make the role, or bring it back to what it is made with.

        Args:
            db: The superuser's session.
            role: The role's name.
            verifier: What PostgreSQL keeps of its password (SCRAM-SHA-256), so that the
                password itself is in no statement, and so in no log of the database's.
        """
        verb = (
            "CREATE"
            if await DatabaseRoleCRUD.is_superuser(db, role) is None
            else "ALTER"
        )
        statement = await db.scalar(
            select(
                func.format(
                    f"{verb} ROLE %I {_ATTRIBUTES} PASSWORD %L",
                    cast(role, Text()),
                    cast(verifier, Text()),
                )
            )
        )
        await DatabaseRoleCRUD._run(db, str(statement))

    @staticmethod
    async def take_back_memberships(db: AsyncSession, role: str) -> list[str]:
        """Take the role out of every other; which. As a member it has that role's
        rights, a superuser's too, or every statement of the server as it was typed."""
        of, member, grantor = (_ROLES.alias(name) for name in ("of", "member", "by"))
        given = _MEMBERSHIPS
        rows = (
            await db.execute(
                select(
                    of.c.rolname.label("of_role"),
                    # No server before PostgreSQL 16 is sure to know who gave it.
                    func.concat(
                        func.format(
                            "REVOKE %I FROM %I", of.c.rolname, member.c.rolname
                        ),
                        literal(" GRANTED BY ", Text())
                        + func.quote_ident(grantor.c.rolname, type_=Text()),
                        " CASCADE",
                    ).label("statement"),
                )
                .select_from(given)
                .join(of, of.c.oid == given.c.roleid)
                .join(member, member.c.oid == given.c.member)
                .outerjoin(grantor, grantor.c.oid == given.c.grantor)
                .where(member.c.rolname == role)
                .order_by(of.c.rolname)
            )
        ).all()
        for row in rows:
            await DatabaseRoleCRUD._run(db, row.statement)
        return [row.of_role for row in rows]

    @staticmethod
    async def create_statement_figures(db: AsyncSession, schema: str) -> None:
        """The one extension a migration makes that only a superuser may. A server without
        its module goes on without, as the migration does."""
        statement = await db.scalar(
            text(
                "SELECT format('CREATE EXTENSION IF NOT EXISTS pg_stat_statements "
                "SCHEMA %I', CAST(:schema AS text))"
            ),
            {"schema": schema},
        )
        try:
            async with db.begin_nested():
                await DatabaseRoleCRUD._run(db, str(statement))
        # swallowed-exceptions: the Database Health page alone goes without, and says so.
        except DBAPIError as error:
            logger.warning(
                "pg_stat_statements was not created",
                exc_info=True,
                extra={"error_type": type(error).__name__},
            )

    @staticmethod
    async def grant(db: AsyncSession, role: str, schema: str) -> None:
        """What the server does besides reading and writing its own tables: it makes tables
        (migrations, TimescaleDB's), and Database Health drops this database's statement
        figures and reads when the database was made. Of the statements it reads its own
        alone: PostgreSQL keeps another role's as typed, a new password among them."""
        statements = await db.scalars(
            text(
                """
                SELECT format('GRANT USAGE, CREATE ON SCHEMA %I TO %I',
                              CAST(:schema AS text), CAST(:role AS text))
                UNION ALL
                SELECT format('GRANT EXECUTE ON FUNCTION '
                              'pg_catalog.pg_stat_file(text, boolean) TO %I',
                              CAST(:role AS text))
                UNION ALL
                SELECT format('GRANT EXECUTE ON FUNCTION %s TO %I',
                              p.oid::regprocedure, CAST(:role AS text))
                FROM pg_proc p
                JOIN pg_depend d ON d.classid = 'pg_proc'::regclass
                                AND d.objid = p.oid AND d.deptype = 'e'
                JOIN pg_extension e ON d.refclassid = 'pg_extension'::regclass
                                   AND e.oid = d.refobjid
                WHERE e.extname = 'pg_stat_statements'
                  AND p.proname = 'pg_stat_statements_reset'
                """
            ),
            {"role": role, "schema": schema},
        )
        for statement in statements.all():
            await DatabaseRoleCRUD._run(db, statement)

    @staticmethod
    async def not_yet_owned(db: AsyncSession, role: str, schema: str) -> list[str]:
        """The statement for each of LuxSwirl's relations that is not the role's yet: its
        tables, the sequences that go with none, and TimescaleDB's aggregates.

        Those are the ones of LuxSwirl's schema that belong to this superuser, or to the
        role LuxSwirl had before. A table that somebody else made there is left, and so are
        a view and a function, of which LuxSwirl has none. TimescaleDB takes a table's
        chunks, and an aggregate's own tables, along.
        """
        aggregates = "SELECT NULL::text AS name WHERE false"
        if await db.scalar(
            text(
                "SELECT to_regclass('timescaledb_information.continuous_aggregates') "
                "IS NOT NULL"
            )
        ):
            aggregates = (
                "SELECT view_name::text AS name "
                "FROM timescaledb_information.continuous_aggregates "
                "WHERE view_schema = :schema"
            )
        statements = await db.scalars(
            text(
                f"""
                SELECT format(
                    'ALTER %s %I.%I OWNER TO %I',
                    CASE c.relkind WHEN 'S' THEN 'SEQUENCE'
                                   WHEN 'v' THEN 'MATERIALIZED VIEW'
                                   ELSE 'TABLE' END,
                    n.nspname, c.relname, CAST(:role AS text)
                )
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = :schema
                  AND (c.relkind IN ('r', 'p', 'S')
                       OR c.relkind = 'v' AND c.relname::text IN (
                           SELECT name FROM ({aggregates}) AS made))
                  AND c.relowner IN (
                      SELECT oid FROM pg_roles WHERE rolname = current_user
                      UNION ALL
                      SELECT relowner FROM pg_class
                      WHERE relnamespace = n.oid AND relname = 'alembic_version')
                  AND c.relowner <> (SELECT oid FROM pg_roles WHERE rolname = :role)
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_depend d
                      WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                        AND d.deptype IN ('a', 'e', 'i'))
                -- Last, so that a run cut off still knows whom LuxSwirl was before.
                ORDER BY c.relname = 'alembic_version', c.relkind, c.relname
                """
            ),
            {"role": role, "schema": schema},
        )
        return list(statements.all())

    @staticmethod
    async def hand_over(db: AsyncSession, statement: str, wait: timedelta) -> None:
        """Run one of `not_yet_owned`'s, giving up on a lock after `wait`: a running
        server's statements queue behind one that waits, and end after 5 seconds."""
        await db.execute(
            select(
                func.set_config(
                    "lock_timeout", f"{wait // timedelta(milliseconds=1)}ms", True
                )
            )
        )
        await DatabaseRoleCRUD._run(db, statement)

    @staticmethod
    async def hand_over_policies(db: AsyncSession, role: str) -> int:
        """Have TimescaleDB run the policies of the role's tables as that role; how many
        it did not yet.

        A new TimescaleDB does this itself as a table changes hands. An older one goes on
        running them as the superuser, whom the server may not answer for: it could change
        none of them any more, and what runs on its tables would run with every right.
        """
        table = await db.scalar(
            text(
                "SELECT c.oid::regclass::text FROM pg_class c "
                "WHERE c.oid IN (to_regclass('_timescaledb_catalog.bgw_job'), "
                "to_regclass('_timescaledb_config.bgw_job')) AND c.relkind = 'r'"
            )
        )
        if table is None:
            return 0
        jobs = (
            await db.scalars(
                text(
                    f"""
                    UPDATE {table} j
                    SET owner = to_regrole(quote_ident(CAST(:role AS text)))
                    FROM _timescaledb_catalog.hypertable h
                    WHERE h.id = j.hypertable_id
                      AND j.owner <> to_regrole(quote_ident(CAST(:role AS text)))
                      AND (SELECT relowner FROM pg_class
                           WHERE oid = to_regclass(
                               format('%I.%I', h.schema_name, h.table_name)))
                          = to_regrole(quote_ident(CAST(:role AS text)))
                    RETURNING j.id
                    """
                ),
                {"role": role},
            )
        ).all()
        # Its scheduler reads its list of jobs again when one is altered, and only then.
        for job in jobs:
            await TimescaleUpdateCRUD.alter_job(db, job)
        return len(jobs)
