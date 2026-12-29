"""The server's own database role, which is no superuser: made by `alembic upgrade`,
the owner of LuxSwirl's tables, able to do all that the server does and nothing on the
database's machine."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from app.core.config import settings
from app.crud.database_maintenance_crud import MAINTAINED_TABLES
from app.crud.statement_stats_crud import StatementStatsCRUD
from app.db import database as _database
from app.db.database import init_timescale, one_off_session
from app.services.core import database_role_core_service as role_service
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService,
)
from app.services.core.database_role_core_service import (
    DatabaseRoleCoreService,
    DatabaseRoleRefusedError,
    scram_verifier,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.statement_stats_core_service import StatementStatsCoreService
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
        assert (support.may_reset, support.reads_all, support.may_read_files) == (
            True,
            True,
            True,
        )
        assert await StatementStatsCRUD.database_made_at(db) is not None
        said = await db.scalar(
            text(
                "SELECT count(*) FROM pg_stat_statements "
                "WHERE query LIKE '%said_by_the_superuser%'"
            )
        )
        assert said
        await StatementStatsCoreService.start_afresh(db, "admin")
        await db.commit()
        assert not await db.scalar(
            text(
                "SELECT count(*) FROM pg_stat_statements s JOIN pg_database d "
                "ON d.oid = s.dbid WHERE d.datname = current_database() "
                "AND query LIKE 'SELECT $1 AS said%'"
            )
        )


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


async def test_a_table_in_use_is_waited_for_and_then_named(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(role_service, "_BETWEEN_TRIES_SECONDS", 0.1)
    monkeypatch.setattr(role_service, "_TRIES", 1)
    await _as_owner("ALTER TABLE checks OWNER TO CURRENT_USER")
    async with one_off_session(WORKER_DATABASE_URL) as reader:
        await reader.execute(text("SELECT count(*) FROM checks"))
        with pytest.raises(DatabaseRoleRefusedError, match="checks.*run this again"):
            await DatabaseRoleCoreService.prepare(WORKER_DATABASE_URL, APP_URL)
        monkeypatch.setattr(role_service, "_TRIES", 30)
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


@pytest.mark.parametrize("app_url", ["", WORKER_DATABASE_URL], ids=["none", "same"])
def test_with_one_address_the_migrations_run_as_before(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, app_url: str
) -> None:
    before = asyncio.run(_role_and_owner())
    _upgrade(monkeypatch, app_url)
    assert asyncio.run(_role_and_owner()) == before
    assert before[0] is False


def test_a_refused_address_stops_the_migrations_and_says_why(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = asyncio.run(_role_and_owner())
    with pytest.raises(CommandError, match="was not migrated: .*names no") as refused:
        _upgrade(monkeypatch, _with(username="pg_monitor"))
    assert "Pl4nted" not in str(refused.value)
    assert asyncio.run(_role_and_owner()) == before
