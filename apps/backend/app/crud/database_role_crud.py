"""The database role the server signs in as: made, given its rights, and made the owner of
LuxSwirl's own tables, by the database's superuser.

Statements that name a role or a table take no bind parameter. So each here is written by
PostgreSQL itself (`format('%I')`), in a block that reads the names from settings of the
transaction (`_given`), to which they are bound.
"""

from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Boolean, Text, column, func, select, table, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.logger import get_logger

logger = get_logger("luxswirl.crud.database_role")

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


class Relation(NamedTuple):
    """One of LuxSwirl's own, as `ALTER ... OWNER TO` calls it."""

    kind: str
    schema: str
    name: str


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
    async def schema_of(db: AsyncSession) -> str:
        """The schema a session makes its tables in, which one that finds PostgreSQL's
        own alone cannot say. With no operator, and a function named with its schema, so
        safe for a superuser whose session finds the role's own too."""
        found = await (await db.connection()).exec_driver_sql(
            "SELECT pg_catalog.current_schema()"
        )
        return str(found.scalar() or "")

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
    async def _given(db: AsyncSession, **values: str) -> None:
        """Give the transaction's next blocks these, each as `luxswirl.<name>`."""
        for name, value in values.items():
            await db.execute(select(func.set_config(f"luxswirl.{name}", value, True)))

    @staticmethod
    async def write_role(db: AsyncSession, role: str, verifier: str) -> None:
        """Make the role, or bring it back to what it is made with: no superuser, no
        other databases or roles, no files and no programs of the database's machine.
        And nothing that would keep the server out: a role made by hand can have an end,
        or a limit.

        Args:
            db: The superuser's session.
            role: The role's name.
            verifier: What PostgreSQL keeps of its password (SCRAM-SHA-256), so that the
                password itself is in no statement, and so in no log of the database's.
        """
        await DatabaseRoleCRUD._given(db, role=role, verifier=verifier)
        await db.execute(
            text(
                """
                DO $$
                DECLARE its text := current_setting('luxswirl.role');
                BEGIN
                    IF to_regrole(quote_ident(its)) IS NULL THEN
                        EXECUTE format('CREATE ROLE %I', its);
                    END IF;
                    EXECUTE format(
                        'ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                        'NOREPLICATION NOBYPASSRLS CONNECTION LIMIT -1 '
                        'VALID UNTIL ''infinity'' PASSWORD %L',
                        its, current_setting('luxswirl.verifier'));
                END $$
                """
            )
        )

    @staticmethod
    async def take_back_memberships(db: AsyncSession, role: str) -> list[str]:
        """Take the role out of every other; which. As a member it has that role's
        rights, a superuser's too, or every statement of the server as it was typed."""
        of, member, giver = (_ROLES.alias(name) for name in ("of", "member", "giver"))
        memberships = (
            await db.execute(
                select(of.c.rolname, giver.c.rolname)
                .select_from(_MEMBERSHIPS)
                .join(of, of.c.oid == _MEMBERSHIPS.c.roleid)
                .join(member, member.c.oid == _MEMBERSHIPS.c.member)
                # No server before PostgreSQL 16 is sure to know who gave it.
                .outerjoin(giver, giver.c.oid == _MEMBERSHIPS.c.grantor)
                .where(member.c.rolname == role)
                .order_by(of.c.rolname)
            )
        ).all()
        for of_role, by_role in memberships:
            await DatabaseRoleCRUD._given(
                db, role=role, of_role=of_role, by_role=by_role or ""
            )
            await db.execute(
                text(
                    """
                    DO $$
                    DECLARE by_role text := current_setting('luxswirl.by_role');
                    BEGIN
                        EXECUTE format('REVOKE %I FROM %I',
                                       current_setting('luxswirl.of_role'),
                                       current_setting('luxswirl.role'))
                            || CASE WHEN by_role = '' THEN ''
                                    ELSE format(' GRANTED BY %I', by_role) END
                            || ' CASCADE';
                    END $$
                    """
                )
            )
        return [of_role for of_role, _ in memberships]

    @staticmethod
    async def create_statement_figures(db: AsyncSession, schema: str) -> None:
        """The one extension a migration makes that only a superuser may. A server without
        its module goes on without, as the migration does."""
        await DatabaseRoleCRUD._given(db, schema=schema)
        try:
            async with db.begin_nested():
                await db.execute(
                    text(
                        """
                        DO $$ BEGIN EXECUTE format(
                            'CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA %I',
                            current_setting('luxswirl.schema')); END $$
                        """
                    )
                )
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
        await DatabaseRoleCRUD._given(db, role=role, schema=schema)
        await db.execute(
            text(
                """
                DO $$
                DECLARE
                    its text := current_setting('luxswirl.role');
                    given oid;
                BEGIN
                    -- Where an operator took from everybody what a database gives them.
                    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I',
                                   current_database(), its);
                    EXECUTE format('GRANT USAGE, CREATE ON SCHEMA %I TO %I',
                                   current_setting('luxswirl.schema'), its);
                    EXECUTE format('GRANT EXECUTE ON FUNCTION '
                                   'pg_catalog.pg_stat_file(text, boolean) TO %I', its);
                    FOR given IN
                        SELECT p.oid
                        FROM pg_proc p
                        JOIN pg_depend d ON d.classid = 'pg_proc'::regclass
                                        AND d.objid = p.oid AND d.deptype = 'e'
                        JOIN pg_extension e ON d.refclassid = 'pg_extension'::regclass
                                           AND e.oid = d.refobjid
                        WHERE e.extname = 'pg_stat_statements'
                          AND p.proname = 'pg_stat_statements_reset'
                    LOOP
                        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I',
                                       given::regprocedure, its);
                    END LOOP;
                END $$
                """
            )
        )

    @staticmethod
    async def not_yet_owned(db: AsyncSession, role: str, schema: str) -> list[Relation]:
        """Each of LuxSwirl's relations that is not the role's yet: its tables, the
        sequences that go with none, and TimescaleDB's aggregates.

        Those are the ones of LuxSwirl's schema that belong to this superuser, or to the
        role LuxSwirl had before. A table that somebody else made there is left, and so are
        a view and a function, of which LuxSwirl has none. TimescaleDB takes a table's
        chunks, and an aggregate's own tables, along.
        """
        aggregates: list[str] = []
        if await db.scalar(
            text(
                "SELECT to_regclass('timescaledb_information.continuous_aggregates') "
                "IS NOT NULL"
            )
        ):
            named = await db.scalars(
                text(
                    "SELECT view_name::text "
                    "FROM timescaledb_information.continuous_aggregates "
                    "WHERE view_schema = :schema"
                ),
                {"schema": schema},
            )
            aggregates = list(named.all())
        relations = await db.execute(
            text(
                """
                SELECT CASE c.relkind WHEN 'S' THEN 'SEQUENCE'
                                      WHEN 'v' THEN 'MATERIALIZED VIEW'
                                      ELSE 'TABLE' END,
                       n.nspname::text, c.relname::text
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = :schema
                  AND (c.relkind IN ('r', 'p', 'S')
                       OR c.relkind = 'v'
                          AND c.relname::text = ANY(CAST(:aggregates AS text[])))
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
            {"role": role, "schema": schema, "aggregates": aggregates},
        )
        return [Relation(*relation) for relation in relations]

    @staticmethod
    async def hand_over(
        db: AsyncSession, role: str, relation: Relation, wait: timedelta
    ) -> None:
        """Run one of `not_yet_owned`'s, giving up on a lock after `wait`: a running
        server's statements queue behind one that waits, and end after 5 seconds."""
        await db.execute(
            select(
                func.set_config(
                    "lock_timeout", f"{wait // timedelta(milliseconds=1)}ms", True
                )
            )
        )
        await DatabaseRoleCRUD._given(
            db,
            role=role,
            kind=relation.kind,
            schema=relation.schema,
            relation=relation.name,
        )
        await db.execute(
            text(
                """
                DO $$ BEGIN EXECUTE format(
                    CASE current_setting('luxswirl.kind')
                        WHEN 'SEQUENCE' THEN 'ALTER SEQUENCE %I.%I OWNER TO %I'
                        WHEN 'MATERIALIZED VIEW'
                            THEN 'ALTER MATERIALIZED VIEW %I.%I OWNER TO %I'
                        ELSE 'ALTER TABLE %I.%I OWNER TO %I' END,
                    current_setting('luxswirl.schema'),
                    current_setting('luxswirl.relation'),
                    current_setting('luxswirl.role')); END $$
                """
            )
        )

    @staticmethod
    async def hand_over_policies(db: AsyncSession, role: str) -> list[int]:
        """Have TimescaleDB run the policies of the role's tables as that role; which it
        did not yet. Its scheduler reads its list of jobs again when one is altered, and
        only then: `TimescaleUpdateCRUD.alter_job` each.

        A new TimescaleDB does this itself as a table changes hands. An older one goes on
        running them as the superuser, whom the server may not answer for: it could change
        none of them any more, and what runs on its tables would run with every right.
        """
        await DatabaseRoleCRUD._given(db, role=role, jobs="")
        await db.execute(
            text(
                """
                DO $$
                DECLARE
                    its regrole := to_regrole(
                        quote_ident(current_setting('luxswirl.role')));
                    jobs regclass;
                    changed text;
                BEGIN
                    SELECT c.oid INTO jobs FROM pg_class c
                    WHERE c.oid IN (to_regclass('_timescaledb_catalog.bgw_job'),
                                    to_regclass('_timescaledb_config.bgw_job'))
                      AND c.relkind = 'r';
                    IF jobs IS NULL THEN RETURN; END IF;
                    EXECUTE format($sql$
                        WITH given AS (
                            UPDATE %s j SET owner = $1
                            FROM _timescaledb_catalog.hypertable h
                            WHERE h.id = j.hypertable_id AND j.owner <> $1
                              AND (SELECT relowner FROM pg_class
                                   WHERE oid = to_regclass(
                                       format('%%I.%%I', h.schema_name, h.table_name)))
                                  = $1
                            RETURNING j.id
                        )
                        SELECT string_agg(id::text, ' ') FROM given
                    $sql$, jobs) INTO changed USING its;
                    PERFORM set_config('luxswirl.jobs', COALESCE(changed, ''), true);
                END $$
                """
            )
        )
        changed = await db.scalar(select(func.current_setting("luxswirl.jobs")))
        return [int(job) for job in str(changed).split()]
