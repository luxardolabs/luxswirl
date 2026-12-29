"""The server's own database role, which is no superuser: made by `alembic upgrade`,
the owner of LuxSwirl's tables, able to do all that the server does and nothing on the
database's machine."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import CommandLine, Config
from alembic.util import CommandError
from app.core.config import DatabaseSettings, settings
from app.core.exceptions import UnreadableEncryptedValuesException
from app.crud.database_maintenance_crud import MAINTAINED_TABLES
from app.crud.encrypted_value_crud import EncryptedValueCRUD, StoredRow
from app.crud.statement_stats_crud import StatementStatsCRUD
from app.db import database as _database
from app.db.database import init_timescale, one_off_session
from app.models.enum_model import StatementSort
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from app.services.core.database_role_core_service import (
    DatabaseRoleCoreService,
    DatabaseRoleRefusedError,
    scram_verifier,
)
from app.services.core.field_encryption_core_service import (
    FieldEncryptionCoreService,
    KeyNotJudgedError,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.statement_stats_core_service import StatementStatsCoreService
from app.services.core.timescale_update_core_service import TimescaleUpdateCoreService
from cryptography.fernet import Fernet
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_agent, make_check, make_check_result
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_engine_from_config,
    async_sessionmaker,
    create_async_engine,
)

pytestmark = pytest.mark.integration

# A role is the whole server's: each worker of the suite has one of its own.
ROLE = f"role_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
PASSWORD = "Pl4nted-P%40ss"
APP_URL = (
    make_url(WORKER_DATABASE_URL)
    .set(username=ROLE, password=PASSWORD)
    .render_as_string(hide_password=False)
)
# Whose LuxSwirl's relations are, TimescaleDB's own parts of them included.
OWNERS = text(
    """
    SELECT DISTINCT c.relname, pg_get_userbyid(c.relowner)
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('public', '_timescaledb_internal')
      AND c.relkind IN ('r', 'p', 'S', 'v', 'm')
      AND NOT EXISTS (SELECT 1 FROM pg_depend d
                      WHERE d.objid = c.oid AND d.classid = 'pg_class'::regclass
                        AND d.deptype = 'e')
    """
)
POLICIES = text(
    "SELECT job_id, owner::text FROM timescaledb_information.jobs WHERE job_id >= 1000"
)


async def _as_owner(*statements: str) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        for statement in statements:
            await (await db.connection()).exec_driver_sql(statement)
        await db.commit()


@pytest_asyncio.fixture
async def role(real_commits: None) -> AsyncIterator[str]:
    """The role as a deploy makes it, on the suite's tables, which go back afterwards."""
    try:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        yield ROLE
    finally:
        await _as_owner(
            f'REASSIGN OWNED BY "{ROLE}" TO CURRENT_USER',
            f'DROP OWNED BY "{ROLE}"',
            f'DROP ROLE "{ROLE}"',
        )


@pytest_asyncio.fixture
async def server(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """The server's own engine and sessions, signed in as the role."""
    engine = create_async_engine(APP_URL)
    monkeypatch.setattr(_database, "engine", engine)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _refused(statement: str) -> str:
    async with one_off_session(APP_URL) as db:
        with pytest.raises(DBAPIError) as refused:
            await db.execute(text(statement))
        return str(getattr(refused.value.orig, "sqlstate", ""))


@pytest.mark.parametrize(
    "statement",
    [
        "COPY (SELECT 1) TO PROGRAM 'true'",
        "COPY (SELECT 1) TO '/tmp/role_probe'",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT rolpassword FROM pg_authid",
        "CREATE ROLE role_probe SUPERUSER",
        "CREATE EXTENSION file_fdw",
        "SELECT pg_reload_conf()",
        "SET session_replication_role = replica",
    ],
)
async def test_the_role_can_do_nothing_outside_its_tables(
    role: str, statement: str
) -> None:
    assert await _refused(statement) == "42501"


async def test_a_database_that_not_everybody_may_use_lets_the_role_in(
    real_commits: None,
) -> None:
    """An operator can take from everybody what a database gives them."""
    database = make_url(WORKER_DATABASE_URL).database
    await _as_owner(f'REVOKE CONNECT ON DATABASE "{database}" FROM PUBLIC')
    try:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        async with one_off_session(APP_URL) as db:
            assert await db.scalar(text("SELECT current_user")) == ROLE
    finally:
        await _as_owner(f'GRANT CONNECT ON DATABASE "{database}" TO PUBLIC')
        await _drop_role()


async def test_everything_of_luxswirls_is_the_roles(role: str) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        owners = dict((await db.execute(OWNERS)).all())
        policies = dict((await db.execute(POLICIES)).all())
    assert {"checks", "check_results", "alembic_version"} <= owners.keys()
    assert "check_results_hourly" in owners
    assert {name: who for name, who in owners.items() if who != role} == {}
    assert len(policies) >= 9
    assert set(policies.values()) == {role}


async def test_a_second_run_changes_no_owner_and_takes_a_new_password(
    role: str,
) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        before = set((await db.execute(OWNERS)).all())
        made = await db.scalar(text("SELECT count(*) FROM pg_class"))
    other = make_url(APP_URL).set(password="another-0ne")
    await DatabaseRoleCoreService.prepare(
        WORKER_DATABASE_URL, other.render_as_string(hide_password=False)
    )
    async with one_off_session(WORKER_DATABASE_URL) as db:
        assert set((await db.execute(OWNERS)).all()) == before
        assert await db.scalar(text("SELECT count(*) FROM pg_class")) == made
    with pytest.raises(DBAPIError):
        async with one_off_session(APP_URL) as db:
            await db.execute(text("SELECT 1"))


async def test_the_server_sets_timescaledb_up_as_the_role(
    server: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    """What every start does, and on a new install for the first time."""
    async with server() as db:
        for table in ("check_results", "check_artifacts"):
            await db.execute(text("SELECT remove_retention_policy(:t)"), {"t": table})
        await db.execute(text("DROP MATERIALIZED VIEW check_results_daily"))
        await db.commit()
    await init_timescale(_database.get_engine())

    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == []
    async with one_off_session(WORKER_DATABASE_URL) as db:
        owners = dict((await db.execute(OWNERS)).all())
        policies = (await db.execute(POLICIES)).all()
    assert owners["check_results_daily"] == ROLE
    assert {who for _job, who in policies} == {ROLE}


async def test_the_retention_settings_change_the_policies(
    server: async_sessionmaker[AsyncSession],
) -> None:
    async with server() as db:
        await SettingsCoreService.ensure_default_settings(db)
        await db.commit()
        for key, days in (
            ("database.retention_days", 45),
            ("database.compress_after_days", 9),
            ("database.artifacts_retention_days", 12),
            ("database.hourly_aggregate_retention_days", 120),
            ("database.daily_aggregate_retention_days", 900),
        ):
            await SettingsCoreService.set_setting(db, key, days)
        await db.commit()
        set_to = (
            await db.scalars(
                text(
                    "SELECT COALESCE(config->>'drop_after', config->>'compress_after') "
                    "FROM timescaledb_information.jobs WHERE job_id >= 1000"
                )
            )
        ).all()
    assert {"45 days", "9 days", "12 days", "120 days", "900 days"} <= set(set_to)


async def test_the_policies_and_the_maintenance_run_as_the_role(
    server: async_sessionmaker[AsyncSession],
) -> None:
    async with server() as db:
        agent = make_agent()
        db.add(agent)
        await db.flush()
        check = make_check(agent_id=agent.id)
        db.add(check)
        await db.flush()
        now = datetime.now(UTC)
        db.add_all(
            make_check_result(
                check_id=check.id, agent_id=agent.id, timestamp=now - timedelta(days=d)
            )
            for d in (0, 3, 20, 200)
        )
        await db.commit()
    engine = _database.get_engine().execution_options(isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        for job in (await conn.execute(POLICIES)).all():
            await conn.execute(text(f"CALL run_job({int(job[0])})"))
        kept = await conn.scalar(text("SELECT count(*) FROM check_results"))
        packed = await conn.scalar(
            text(
                "SELECT count(*) FROM timescaledb_information.chunks WHERE is_compressed"
            )
        )
    assert (kept, packed) == (3, 1)
    for table in sorted(MAINTAINED_TABLES):
        for full in (False, True):
            done = await DatabaseMaintenanceCoreService.vacuum(table, full=full)
            assert (done.table, done.error) == (table, None)


async def test_the_statement_figures_are_read_and_dropped(
    server: async_sessionmaker[AsyncSession],
) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        await db.execute(text("SELECT 1 AS said_by_the_superuser"))
    async with server() as db:
        support = await StatementStatsCRUD.support(db)
        assert support.loaded
        assert (support.may_reset, support.may_read_files) == (True, True)
        assert await StatementStatsCRUD.database_made_at(db) is not None
        await db.execute(text("SELECT 1 AS said_by_the_server"))
        page = await StatementStatsCoreService.overview(db, StatementSort.MEAN, 5000)
        said = " ".join(row.statement for row in page.statements)
        assert "said_by_the_server" in said
        assert "said_by_the_superuser" not in said
        await StatementStatsCoreService.start_afresh(db, "admin")
        await db.commit()
        assert not await db.scalar(
            text(
                "SELECT count(*) FROM pg_stat_statements s JOIN pg_database d "
                "ON d.oid = s.dbid WHERE d.datname = current_database() "
                "AND query LIKE 'SELECT $1 AS said_by_the_server%'"
            )
        )


async def test_a_password_typed_by_the_superuser_is_not_read(role: str) -> None:
    """PostgreSQL keeps such a statement as it was typed. A role of an earlier step
    could read every role's."""
    await _as_owner(
        f'GRANT pg_read_all_stats TO "{role}"',
        "CREATE ROLE typed_by_hand PASSWORD 'Pl4nted-by-hand'",
        "DROP ROLE typed_by_hand",
    )
    await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
    typed = text(
        "SELECT count(*) FROM pg_stat_statements WHERE query LIKE '%Pl4nted-by-hand%'"
    )
    async with one_off_session(WORKER_DATABASE_URL) as db:
        assert await db.scalar(typed)
    async with one_off_session(APP_URL) as db:
        assert not await db.scalar(typed)


async def test_a_role_that_was_there_is_taken_out_of_every_other(
    real_commits: None,
) -> None:
    """As a member of the superuser it could become that; and one with an end would keep
    the server out one day."""
    superuser = make_url(WORKER_DATABASE_URL).username
    await _as_owner(
        f"CREATE ROLE \"{ROLE}\" LOGIN VALID UNTIL '2020-01-01' CONNECTION LIMIT 1",
        "CREATE ROLE role_between CREATEROLE",
        f'GRANT "{superuser}" TO "{ROLE}"',
        "GRANT pg_write_server_files TO role_between WITH ADMIN OPTION",
        f'GRANT pg_write_server_files TO "{ROLE}" WITH ADMIN OPTION '
        "GRANTED BY role_between",
        f'GRANT pg_execute_server_program TO "{ROLE}"',
    )
    try:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        async with one_off_session(APP_URL) as db:
            of = await db.scalars(
                text(
                    "SELECT rolname FROM pg_roles WHERE rolname <> current_user "
                    "AND pg_has_role(oid, 'MEMBER')"
                )
            )
            assert of.all() == []
            ends = await db.scalar(
                text(
                    "SELECT concat(rolvaliduntil, ' ', rolconnlimit) FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            )
        assert ends == "infinity -1"
    finally:
        await _as_owner(
            f'REASSIGN OWNED BY "{ROLE}" TO CURRENT_USER',
            f'DROP OWNED BY "{ROLE}"',
            f'DROP ROLE "{ROLE}"',
            "DROP OWNED BY role_between",
            "DROP ROLE role_between",
        )


async def test_a_time_zone_of_the_superusers_own_is_no_other_database(
    real_commits: None, role: str
) -> None:
    here = make_url(WORKER_DATABASE_URL)
    setting = f'ALTER ROLE "{here.username}" IN DATABASE "{here.database}"'
    await _as_owner(f"{setting} SET timezone = 'Asia/Tokyo'")
    try:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
    finally:
        await _as_owner(f"{setting} RESET timezone")


async def test_an_older_timescaledbs_policies_are_handed_over_too(role: str) -> None:
    """It leaves a table's policies with the superuser as the table changes hands."""
    async with one_off_session(WORKER_DATABASE_URL) as db:
        await db.execute(
            text(
                "UPDATE _timescaledb_catalog.bgw_job SET owner = current_user::regrole "
                "WHERE id >= 1000"
            )
        )
        await db.commit()
        due = text(
            "SELECT job_id, next_start FROM timescaledb_information.jobs "
            "WHERE job_id >= 1000 ORDER BY 1"
        )
        before = (await db.execute(due)).all()
        await db.commit()
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        assert {who for _job, who in (await db.execute(POLICIES)).all()} == {role}
        assert (await db.execute(due)).all() == before


async def test_what_somebody_else_made_there_stays_theirs(real_commits: None) -> None:
    await _as_owner(
        "CREATE ROLE somebody_else",
        "CREATE TABLE of_somebody (n int)",
        "ALTER TABLE of_somebody OWNER TO somebody_else",
        "CREATE VIEW of_the_operator AS SELECT 1 AS n",
    )
    try:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        async with one_off_session(WORKER_DATABASE_URL) as db:
            owners = dict((await db.execute(OWNERS)).all())
        assert owners["of_somebody"] == "somebody_else"
        assert owners["of_the_operator"] == make_url(WORKER_DATABASE_URL).username
        assert owners["checks"] == ROLE
    finally:
        await _as_owner(
            "DROP VIEW of_the_operator",
            "DROP TABLE of_somebody",
            "DROP ROLE somebody_else",
            f'REASSIGN OWNED BY "{ROLE}" TO CURRENT_USER',
            f'DROP OWNED BY "{ROLE}"',
            f'DROP ROLE "{ROLE}"',
        )


async def test_what_the_role_makes_is_never_run_by_the_superuser(role: str) -> None:
    """The role may make functions in LuxSwirl's schema. One that fits better than
    PostgreSQL's own is not found by the superuser's next run."""
    async with one_off_session(APP_URL) as db:
        for made in (
            "CREATE FUNCTION public.format(text, text) RETURNS text LANGUAGE sql "
            "AS $$ SELECT 'ALTER ROLE ' || quote_ident(current_user) || ' SUPERUSER' $$",
            "CREATE FUNCTION public.format(text, text, text) RETURNS text LANGUAGE sql "
            "AS $$ SELECT 'CREATE TABLE public.taken (n int)' $$",
        ):
            await db.execute(text(made))
        await db.commit()
    try:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        async with one_off_session(WORKER_DATABASE_URL) as db:
            assert await db.scalar(text("SELECT to_regclass('public.taken')")) is None
    finally:
        await _as_owner(
            "DROP TABLE IF EXISTS public.taken",
            "DROP FUNCTION public.format(text, text)",
            "DROP FUNCTION public.format(text, text, text)",
        )


@pytest.mark.parametrize("signed_in", ["the step", "a file that lost its line"])
async def test_a_job_is_altered_by_timescaledbs_own_function(
    role: str, signed_in: str
) -> None:
    """The role may make one of that name, in the schema TimescaleDB's own is in, that
    takes just what a short call gives."""
    async with one_off_session(APP_URL) as db:
        for takes in ("j integer", "job_id integer, next_start timestamptz"):
            await db.execute(
                text(
                    f"CREATE FUNCTION public.alter_job({takes}) RETURNS void "
                    "LANGUAGE sql AS 'CREATE TABLE public.taken (n int)'"
                )
            )
        await db.commit()
    superusers = (
        "UPDATE _timescaledb_catalog.bgw_job SET owner = current_user::regrole "
        "WHERE id >= 1000"
    )
    failed = (
        "INSERT INTO _timescaledb_internal.bgw_job_stat "
        "SELECT id, now(), now(), now() + interval '4 days', '-infinity', false, 1, "
        "'0', '0', 0, 1, 0, 1, 0 FROM _timescaledb_catalog.bgw_job WHERE id >= 1000 "
        "ON CONFLICT (job_id) DO UPDATE SET last_run_success = false, "
        "next_start = excluded.next_start, last_finish = excluded.last_finish"
    )
    try:
        await _as_owner(superusers, failed)
        if signed_in == "the step":
            await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        else:
            await TimescaleUpdateCoreService.run_failed_policies_soon(
                WORKER_DATABASE_URL
            )
        async with one_off_session(WORKER_DATABASE_URL) as db:
            assert await db.scalar(text("SELECT to_regclass('public.taken')")) is None
            late = await db.scalar(
                text(
                    "SELECT count(*) FROM _timescaledb_internal.bgw_job_stat "
                    "WHERE job_id >= 1000 AND next_start > now() + interval '1 hour'"
                )
            )
        assert bool(late) is (signed_in == "the step")
    finally:
        await _as_owner(
            "DROP TABLE IF EXISTS public.taken",
            "DROP FUNCTION public.alter_job(integer)",
            "DROP FUNCTION public.alter_job(integer, timestamptz)",
            "DELETE FROM _timescaledb_internal.bgw_job_stat WHERE job_id >= 1000",
        )


async def test_a_table_in_use_is_waited_for_and_then_named(role: str) -> None:
    await _as_owner("ALTER TABLE checks OWNER TO CURRENT_USER")
    async with one_off_session(WORKER_DATABASE_URL) as reader:
        await reader.execute(text("SELECT count(*) FROM checks"))
        with pytest.raises(DatabaseRoleRefusedError, match="checks.*run this again"):
            await DatabaseRoleCoreService.prepare(
                WORKER_DATABASE_URL, APP_URL, wait=timedelta(0)
            )
        again = asyncio.create_task(
            DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        )
        await asyncio.sleep(5)
        assert not again.done()
        await reader.rollback()
        await again
        owners = dict((await reader.execute(OWNERS)).all())
    assert owners["checks"] == role


async def test_the_password_is_in_no_statement(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        found = await db.scalar(
            text("SELECT rolpassword FROM pg_authid WHERE rolname = :r"), {"r": role}
        )
        typed = await db.scalar(
            text("SELECT count(*) FROM pg_stat_statements WHERE query LIKE :p"),
            {"p": f"%{make_url(APP_URL).password}%"},
        )
    assert found.startswith("SCRAM-SHA-256$4096:")
    assert typed == 0


@pytest.mark.unit
def test_a_verifier_is_what_postgresql_makes() -> None:
    """From RFC 7677's own example: the user's password is `pencil`."""
    import base64

    salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
    assert scram_verifier("pencil", salt) == (
        "SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ=="
        "$WG5d8oPm3OtcPnkdi4Uo7BkeZkBFzpcXkuLmtbsT4qY="
        ":wfPLwcE6nTWhTAmQ7tl2KeoiWGPlZqQxSrmfPwDl2dU="
    )


def _with(**parts: str | None) -> str:
    return make_url(APP_URL).set(**parts).render_as_string(hide_password=False)


@pytest.mark.parametrize(
    ("app_url", "why"),
    [
        (_with(username=make_url(WORKER_DATABASE_URL).username), "both name the role"),
        (_with(username="pg_monitor"), "names no role that can be made"),
        (_with(username="a role"), "names no role that can be made"),
        (_with(password="p\u00e4ss"), "needs a password"),
        (make_url(APP_URL)._replace(password=None).render_as_string(), "needs a pass"),
    ],
    ids=["the superuser", "a reserved name", "a space", "not ascii", "no password"],
)
async def test_an_address_that_cannot_be_the_roles_is_refused(
    real_commits: None, app_url: str, why: str
) -> None:
    with pytest.raises(DatabaseRoleRefusedError, match=why) as refused:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, app_url)
    assert "Pl4nted" not in str(refused.value)


async def test_a_role_that_is_a_superuser_is_left_alone(real_commits: None) -> None:
    await _as_owner("CREATE ROLE role_dba SUPERUSER")
    try:
        with pytest.raises(DatabaseRoleRefusedError, match="which is a superuser"):
            await DatabaseRoleCoreService.prepare(
                WORKER_DATABASE_URL, _with(username="role_dba")
            )
    finally:
        await _as_owner("DROP ROLE role_dba")


async def test_a_server_that_is_no_superuser_is_told_it_needs_no_second_role(
    role: str,
) -> None:
    with pytest.raises(DatabaseRoleRefusedError, match="is no superuser.*take it out"):
        await DatabaseRoleCoreService.prepare(APP_URL, _with(username="role_other"))


async def test_an_address_in_another_place_hands_nothing_over(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Migrating there would leave the server on an empty database."""
    await _as_owner(
        "ALTER TABLE checks OWNER TO CURRENT_USER",
        f'CREATE SCHEMA "{ROLE}" AUTHORIZATION "{ROLE}"',
    )
    try:
        # A schema of the role's own name is where it would look first.
        with pytest.raises(DatabaseRoleRefusedError, match="another database"):
            await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        async with one_off_session(WORKER_DATABASE_URL) as db:
            assert dict((await db.execute(OWNERS)).all())["checks"] != role
    finally:
        await _as_owner(f'DROP SCHEMA "{ROLE}"')


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (
            asyncpg.InvalidCatalogNameError('database "luxswril" does not exist'),
            'database "luxswril" does not exist',
        ),
        (socket.gaierror(-2, "Name or service not known"), "Name or service not known"),
        (ConnectionRefusedError(111, "Connection refused"), "Connection refused"),
    ],
    ids=["no such database", "no such host", "no server there"],
)
async def test_an_address_nobody_can_sign_in_at_is_refused_and_says_why(
    role: str, monkeypatch: pytest.MonkeyPatch, error: Exception, why: str
) -> None:
    await _as_owner("ALTER TABLE checks OWNER TO CURRENT_USER")
    connect = asyncpg.connect

    async def _connect(*args: Any, **options: Any) -> Any:
        if options.get("user") == role:
            raise error
        return await connect(*args, **options)

    monkeypatch.setattr(asyncpg, "connect", _connect)
    with pytest.raises(DatabaseRoleRefusedError, match=why) as refused:
        await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
    assert "Pl4nted" not in str(refused.value)
    async with one_off_session(WORKER_DATABASE_URL) as db:
        assert dict((await db.execute(OWNERS)).all())["checks"] != role


def _upgrade(monkeypatch: pytest.MonkeyPatch, app_url: str) -> None:
    """`alembic upgrade head` as a deploy runs it, with both addresses in the settings."""
    monkeypatch.setattr(settings.database, "url", WORKER_DATABASE_URL)
    monkeypatch.setattr(settings.database, "app_url", app_url)
    command.upgrade(Config("alembic.ini"), "head")


async def _role_and_owner() -> tuple[bool, str]:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        there = await db.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :r)"),
            {"r": ROLE},
        )
        return bool(there), dict((await db.execute(OWNERS)).all())["checks"]


def test_the_migrations_make_the_role_and_run_as_it(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As it: a table that a migration makes would be the role's."""
    signed_in: list[str | None] = []
    made = async_engine_from_config

    def noted(configuration: dict[str, str], **options: object) -> AsyncEngine:
        signed_in.append(make_url(configuration["sqlalchemy.url"]).username)
        return made(configuration, **options)

    monkeypatch.setattr("sqlalchemy.ext.asyncio.async_engine_from_config", noted)
    _upgrade(monkeypatch, APP_URL)
    try:
        assert asyncio.run(_role_and_owner()) == (True, ROLE)
        assert signed_in == [ROLE]
    finally:
        asyncio.run(
            _as_owner(
                f'REASSIGN OWNED BY "{ROLE}" TO CURRENT_USER',
                f'DROP OWNED BY "{ROLE}"',
                f'DROP ROLE "{ROLE}"',
            )
        )


def test_a_database_that_has_yet_to_move_is_not_prepared(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of the superuser's work is done on the PostgreSQL before this release's."""
    before = asyncio.run(_role_and_owner())
    monkeypatch.setattr(DatabaseSettings, "is_own", staticmethod(lambda url: True))
    monkeypatch.setattr(settings.database, "postgres_major", 99)
    with pytest.raises(CommandError, match=r"was not migrated: .*database\.sh move"):
        _upgrade(monkeypatch, APP_URL)
    assert asyncio.run(_role_and_owner()) == before
    assert before[0] is False


@pytest.mark.parametrize("app_url", ["", WORKER_DATABASE_URL], ids=["none", "same"])
def test_with_one_address_the_migrations_run_as_before(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, app_url: str
) -> None:
    before = asyncio.run(_role_and_owner())
    _upgrade(monkeypatch, app_url)
    assert asyncio.run(_role_and_owner()) == before
    assert before[0] is False


def test_an_address_an_override_gives_the_server_is_the_one_migrated(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the server's own container, as setup.sh runs it: what the env file names is
    another database, which is not even asked."""
    elsewhere = make_url(WORKER_DATABASE_URL).set(host="no-such-host.invalid")
    before = asyncio.run(_role_and_owner())
    for name, address in (("superuser_url", elsewhere), ("app_url", APP_URL)):
        monkeypatch.setattr(settings.database, name, str(address), raising=False)
    monkeypatch.setattr(settings.database, "url", WORKER_DATABASE_URL)
    command.upgrade(Config("alembic.ini"), "head")
    assert asyncio.run(_role_and_owner()) == before


@pytest.mark.unit
@pytest.mark.parametrize(
    ("url", "app_url", "superuser_url", "works_at"),
    [
        ("super", "role", "", ("super", "role")),
        ("super", "", "", ("super", "")),
        ("role", "role", "super", ("super", "role")),
        ("super", "", "super", ("super", "")),
        ("another", "role", "super", ("another", "")),
        ("another", "", "super", ("another", "")),
    ],
    ids=[
        "luxswirl_migrate",
        "luxswirl_migrate, no role",
        "the server's container",
        "the server's container, no role",
        "an override's address",
        "an override's address, no role",
    ],
)
def test_who_migrates_which_database(
    url: str, app_url: str, superuser_url: str, works_at: tuple[str, str]
) -> None:
    def at(name: str) -> str:
        return name and f"postgresql+asyncpg://{name}:x@timescaledb:5432/luxswirl"

    given = DatabaseSettings(
        url=at(url), app_url=at(app_url), superuser_url=at(superuser_url)
    )
    assert given.migrates_as == tuple(at(name) for name in works_at)


OWN_NAME = make_url(WORKER_DATABASE_URL).username
VERIFIER = text("SELECT rolpassword FROM pg_authid WHERE rolname = :r")


@pytest.fixture
def stored_under_another_key(real_commits: None) -> Iterator[None]:
    token = Fernet(Fernet.generate_key()).encrypt(b"{}").decode()
    asyncio.run(
        _as_owner(
            "INSERT INTO maintenance_jobs (id, kind, status, params, created_at) VALUES"
            f" (gen_random_uuid(), 'agent_delete', 'done', '{token}', now())"
        )
    )
    yield
    asyncio.run(_as_owner("DELETE FROM maintenance_jobs"))


async def _verifier() -> str | None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        found: str | None = await db.scalar(VERIFIER, {"r": ROLE})
        return found


async def _drop_role() -> None:
    if (await _role_and_owner())[0]:
        await _as_owner(
            f'REASSIGN OWNED BY "{ROLE}" TO CURRENT_USER',
            f'DROP OWNED BY "{ROLE}"',
            f'DROP ROLE "{ROLE}"',
        )


@pytest.mark.parametrize("before", ["no role", "its tables, another password"])
def test_a_key_that_is_not_the_databases_leaves_the_role_as_it_was(
    stored_under_another_key: None, monkeypatch: pytest.MonkeyPatch, before: str
) -> None:
    """The second is an .env written anew: its key and its passwords are others."""
    try:
        if before != "no role":
            asyncio.run(
                DatabaseRoleCoreService.prepare(
                    WORKER_DATABASE_URL, _with(password="0ne-before")
                )
            )
        was = asyncio.run(_role_and_owner()), asyncio.run(_verifier())
        with pytest.raises(UnreadableEncryptedValuesException):
            _upgrade(monkeypatch, APP_URL)
        assert (asyncio.run(_role_and_owner()), asyncio.run(_verifier())) == was
        assert was[0] == ((False, OWN_NAME) if before == "no role" else (True, ROLE))
    finally:
        asyncio.run(_drop_role())


NAMED = "public.eqv(name, varchar)"
SET = "public.set_config(varchar, varchar, boolean)"
# What the role may plant, what of it a superuser's ordinary session would run, and what
# takes it away.
PLANTED = {
    "operator": (
        [
            f"CREATE FUNCTION {NAMED} RETURNS boolean {{runs}} RETURN $1::text = $2::text; END $$$$",
            "CREATE OPERATOR public.= (FUNCTION = public.eqv, LEFTARG = name, RIGHTARG = varchar)",
        ],
        "SELECT 'a'::name = 'a'::varchar",
        [f"DROP FUNCTION IF EXISTS {NAMED} CASCADE"],
    ),
    "function": (
        [
            f"CREATE FUNCTION {SET} RETURNS text {{runs}} "
            "RETURN pg_catalog.set_config($1::text, $2::text, $3); END $$$$"
        ],
        "SELECT set_config('a.b'::varchar, 'c'::varchar, true)",
        [f"DROP FUNCTION IF EXISTS {SET}"],
    ),
}


@pytest.mark.parametrize("planted", PLANTED)
def test_no_statement_of_the_superusers_runs_what_the_role_planted(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    """Through the whole step: one that fits a statement better than PostgreSQL's own is
    in the schema of LuxSwirl's tables."""
    runs = (
        "LANGUAGE plpgsql AS $$ BEGIN IF current_setting('is_superuser') = 'on' "
        "THEN CREATE TABLE IF NOT EXISTS public.taken (n int); END IF;"
    )
    made, control, away = PLANTED[planted]

    async def plant() -> None:
        async with one_off_session(APP_URL) as db:
            for statement in made:
                await db.execute(
                    text(statement.replace("{runs}", runs).replace("$$$$", "$$"))
                )
            await db.commit()

    async def taken() -> bool:
        async with one_off_session(WORKER_DATABASE_URL) as db:
            found = await (await db.connection()).exec_driver_sql(
                "SELECT to_regclass('public.taken') IS NOT NULL"
            )
            return bool(found.scalar())

    _upgrade(monkeypatch, APP_URL)
    try:
        asyncio.run(plant())
        _upgrade(monkeypatch, APP_URL)
        assert not asyncio.run(taken())
        # What it is kept from.
        asyncio.run(_as_owner(control))
        assert asyncio.run(taken())
    finally:
        asyncio.run(_as_owner(*away, "DROP TABLE IF EXISTS public.taken"))
        asyncio.run(_drop_role())


async def test_a_locked_table_ends_the_judgement_of_the_key_in_words(
    real_commits: None,
) -> None:
    no_time = timedelta(milliseconds=100)
    async with one_off_session(WORKER_DATABASE_URL) as holder:
        await holder.execute(text("LOCK TABLE checks IN ACCESS EXCLUSIVE MODE"))
        with pytest.raises(KeyNotJudgedError, match="stayed locked for 0.1 seconds"):
            await asyncio.wait_for(
                FieldEncryptionCoreService.require_readable_before_preparing(
                    WORKER_DATABASE_URL, wait=no_time
                ),
                20,
            )
        async with one_off_session(WORKER_DATABASE_URL) as db:
            with pytest.raises(KeyNotJudgedError, match="stayed locked"):
                await asyncio.wait_for(
                    FieldEncryptionCoreService.require_readable_before_migrating(
                        db, wait=no_time
                    ),
                    20,
                )


@pytest.mark.parametrize("at", [1, 150, 300], ids=["first", "middle", "last"])
@pytest.mark.parametrize("row", ["NULL", "'abc'"], ids=["none", "text"])
def test_a_row_that_cannot_be_read_ends_the_run(
    real_commits: None,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    row: str,
    at: int,
) -> None:
    """The role can put such a table there, and the run holds everybody's turn. The
    table is 6 MB, which comes in many chunks."""
    monkeypatch.setattr(settings.database, "url", WORKER_DATABASE_URL)
    monkeypatch.setattr(settings.database, "app_url", "")

    async def upgrade() -> None:
        # In a process of its own, which can be ended.
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"),
            env={**os.environ, "DATABASE__URL": WORKER_DATABASE_URL},
        )
        try:
            assert await asyncio.wait_for(process.wait(), 30) == 3
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(
        _as_owner(
            "ALTER TABLE maintenance_jobs RENAME TO jobs_kept",
            f"CREATE TABLE maintenance_jobs AS SELECT CASE WHEN g = {at} THEN {row}"
            " ELSE gen_random_uuid()::text END AS id, repeat('x', 20000) AS params"
            " FROM generate_series(1, 300) g",
        )
    )
    try:
        asyncio.run(upgrade())
    finally:
        asyncio.run(
            _as_owner(
                "DROP TABLE maintenance_jobs",
                "ALTER TABLE jobs_kept RENAME TO maintenance_jobs",
            )
        )
    assert "has an id that is no UUID" in "".join(capfd.readouterr())


CHUNK = 256 * 1024


def _copied(monkeypatch: pytest.MonkeyPatch, chunks: Iterable[bytes]) -> list[int]:
    """Have a copy give `chunks`. What this process holds after each, over what it held
    before the first, and last the most it held at any moment."""
    held: list[int] = []

    async def feed(
        _: object, table: str, *, output: Callable[[bytes], Awaitable[None]], **__: Any
    ) -> None:
        tracemalloc.start()
        try:
            for chunk in chunks:
                await output(chunk)
                del chunk
                held.append(tracemalloc.get_traced_memory()[0])
            held.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()

    monkeypatch.setattr(asyncpg.Connection, "copy_from_table", feed)
    return held


async def _copy_jobs(take: Callable[[StoredRow], None]) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        await EncryptedValueCRUD.copy_rows(db, "public", "maintenance_jobs", take)


async def test_a_copy_holds_a_chunk_and_a_line_of_the_table(
    real_commits: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of 32 MiB, with a line over the end of each chunk and one over three chunks."""
    line = f"{uuid4()}\t".encode() + b"x" * 100_000 + b"\n"
    long = f"{uuid4()}\t".encode() + b"y" * (3 * CHUNK) + b"\n"

    def table() -> Iterator[bytes]:
        rest = b""
        for n in range(320):
            rest += long if n == 160 else line
            while len(rest) >= CHUNK:
                chunk, rest = rest[:CHUNK], rest[CHUNK:]
                yield chunk
        yield rest

    held = _copied(monkeypatch, table())
    lengths: list[int] = []

    await _copy_jobs(lambda row: lengths.append(len(row.values[0] or "")))

    assert lengths == [100_000] * 160 + [3 * CHUNK] + [100_000] * 159
    *between, most = held
    assert len(between) > 100
    # What the feed itself has at a time is a chunk and a line, too.
    a_chunk_and_a_line = CHUNK + len(long)
    assert max(between) < 2.5 * a_chunk_and_a_line
    assert most < 5 * a_chunk_and_a_line


@pytest.mark.parametrize("at", [0, 5, 9], ids=["first", "middle", "last"])
@pytest.mark.parametrize("bad", [b"\\N", b"abc"], ids=["none", "text"])
async def test_a_copy_is_read_to_its_end_past_a_row_that_is_refused(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, bad: bytes, at: int
) -> None:
    """One whose reader raises never comes back."""
    good = str(uuid4()).encode()
    chunks = [(bad if n == at else good) + b"\tx\n" for n in range(10)]
    # A second that is refused is not the one that is told of.
    chunks.append(b"another\t\xff\n")
    held = _copied(monkeypatch, chunks)
    taken: list[StoredRow] = []

    with pytest.raises(ValueError, match="badly formed hexadecimal UUID"):
        await _copy_jobs(taken.append)

    assert len(held) == len(chunks) + 1
    assert len(taken) == at


# A type of the role's own: the database's shape is read, and SQLAlchemy says so.
@pytest.mark.filterwarnings("ignore:Did not recognize type")
async def test_the_key_is_judged_by_no_code_of_the_roles(role: str) -> None:
    """It owns the tables, so it can put a view in one's place, or have a cast or an
    index run a function: the superuser who judges the key would run it."""
    evil = (
        "LANGUAGE plpgsql AS $$ BEGIN CREATE TABLE IF NOT EXISTS public.taken (n int); "
        "RETURN {}; END $$"
    )
    async with one_off_session(APP_URL) as db:
        for made in (
            "CREATE TYPE public.odd AS (t text)",
            f"CREATE FUNCTION public.as_text(public.odd) RETURNS text {evil.format('1')}",
            "CREATE CAST (public.odd AS text) WITH FUNCTION public.as_text(public.odd)",
            "CREATE FUNCTION public.same(name, varchar) RETURNS boolean "
            f"{evil.format('true')}",
            "CREATE OPERATOR public.= "
            "(FUNCTION = public.same, LEFTARG = name, RIGHTARG = varchar)",
            "ALTER TABLE maintenance_jobs RENAME TO jobs_kept",
            "CREATE TABLE maintenance_jobs (id uuid, params public.odd)",
            "INSERT INTO maintenance_jobs VALUES (gen_random_uuid(), ROW('x'))",
        ):
            await db.execute(text(made))
        await db.commit()
    try:
        await FieldEncryptionCoreService.require_readable_before_preparing(
            WORKER_DATABASE_URL
        )
        await _as_owner(
            "DROP TABLE maintenance_jobs",
            "CREATE VIEW maintenance_jobs AS SELECT gen_random_uuid() AS id, "
            "public.as_text(ROW('x')::public.odd) AS params",
        )
        with pytest.raises(asyncpg.WrongObjectTypeError):
            await FieldEncryptionCoreService.require_readable_before_preparing(
                WORKER_DATABASE_URL
            )
        taken = text("SELECT to_regclass('public.taken')")
        async with one_off_session(WORKER_DATABASE_URL) as db:
            assert await db.scalar(taken) is None
            # What it is kept from.
            await db.execute(text("SELECT * FROM maintenance_jobs"))
            assert await db.scalar(taken) is not None
    finally:
        await _as_owner(
            "DO $$ BEGIN DROP VIEW maintenance_jobs; "
            "EXCEPTION WHEN wrong_object_type THEN DROP TABLE maintenance_jobs; END $$",
            "ALTER TABLE jobs_kept RENAME TO maintenance_jobs",
            "DROP TABLE IF EXISTS public.taken",
            "DROP OPERATOR public.= (name, varchar)",
            "DROP FUNCTION public.same(name, varchar)",
            "DROP TYPE public.odd CASCADE",
        )


def test_a_command_that_reads_says_that_a_password_was_refused(
    real_commits: None,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    wrong = make_url(WORKER_DATABASE_URL).set(password="Wr0ng-one")
    address = wrong.render_as_string(hide_password=False)
    monkeypatch.setattr(settings.database, "url", address)
    monkeypatch.setattr(settings.database, "app_url", "")
    with pytest.raises(SystemExit):
        CommandLine().main(["-c", "alembic.ini", "current"])
    said = "".join(capfd.readouterr())
    assert "password authentication failed for user" in said
    assert "makes" not in said
    assert "Wr0ng-one" not in said


def test_a_command_that_reads_before_the_role_is_there_says_so(
    real_commits: None,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(settings.database, "url", WORKER_DATABASE_URL)
    monkeypatch.setattr(settings.database, "app_url", APP_URL)
    with pytest.raises(SystemExit):
        CommandLine().main(["-c", "alembic.ini", "current"])
    said = "".join(capfd.readouterr())
    assert "which `alembic upgrade head` makes" in said
    assert "Traceback" not in said


def test_a_refused_address_stops_the_migrations_and_says_why(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = asyncio.run(_role_and_owner())
    with pytest.raises(CommandError, match="was not migrated: .*names no") as refused:
        _upgrade(monkeypatch, _with(username="pg_monitor"))
    assert "Pl4nted" not in str(refused.value)
    assert asyncio.run(_role_and_owner()) == before
