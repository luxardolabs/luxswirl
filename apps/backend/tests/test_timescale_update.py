"""An install whose TimescaleDB is older than its image: `alembic upgrade head`, as a
deploy runs it, brings the extension up to date first.

The suite's database has one TimescaleDB, so here its age is said. A database really made
with an older one is upgraded, deployed and restored in tests/install/ (`timescale`)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import asyncpg
import pytest
from alembic import command
from alembic.config import CommandLine, Config
from alembic.util import CommandError
from app.core.config import DatabaseSettings, settings
from app.core.exceptions import UnreadableEncryptedValuesException
from app.crud.timescale_update_crud import (
    InTheWay,
    TimescaleUpdateCRUD,
    TimescaleVersions,
)
from app.db import migration_locks
from app.db.database import engine, one_off_connection, one_off_session
from app.services.core import timescale_update_core_service as update_service
from app.services.core.timescale_update_core_service import (
    TimescaleUpdateCoreService,
    is_older,
)
from cryptography.fernet import Fernet
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.another_run import another_run
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

FAILED_WITH = asyncpg.InsufficientResourcesError("could not extend file")
BUSY = asyncpg.LockNotAvailableError("canceling statement due to lock timeout")


class Database:
    """compose.yml's own database, with an extension that is older until it is updated."""

    def __init__(self) -> None:
        self.has = TimescaleVersions("2.22.1", "2.32.3", True)
        self.did: list[str] = []
        self.fails: list[Exception] = []
        self.blocked_by: list[InTheWay] = []

    async def versions(self, db: AsyncSession) -> TimescaleVersions:
        return self.has

    async def in_the_way(
        self, db: AsyncSession, versions: TimescaleVersions
    ) -> list[InTheWay]:
        return self.blocked_by

    async def update(self, url: str) -> None:
        self.did.append("update")
        if self.fails:
            raise self.fails.pop(0)
        self.has = self.has._replace(installed=self.has.available)

    async def end_other_sessions(self, db: AsyncSession, keep: int | None) -> int:
        self.did.append("end sessions")
        return 1

    async def run_failed_policies_soon(self, db: AsyncSession, within: object) -> int:
        self.did.append("policies soon")
        return 1


@pytest.fixture
def database(real_commits: None, monkeypatch: pytest.MonkeyPatch) -> Database:
    fake = Database()
    for name in (
        "versions",
        "in_the_way",
        "update",
        "end_other_sessions",
        "run_failed_policies_soon",
    ):
        monkeypatch.setattr(TimescaleUpdateCRUD, name, getattr(fake, name))
    monkeypatch.setattr(DatabaseSettings, "is_own", staticmethod(lambda url: True))
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    monkeypatch.setattr(settings.database, "url", WORKER_DATABASE_URL)
    monkeypatch.setattr(settings.database, "app_url", "")
    return fake


def _deploy() -> None:
    command.upgrade(Config("alembic.ini"), "head")


def test_a_deploy_updates_an_older_one_once(database: Database) -> None:
    """And ends the sessions that have the older one loaded: each gets nothing but
    errors, a running server's too."""
    _deploy()
    assert database.did == ["update", "end sessions", "policies soon"]
    _deploy()
    assert database.did == ["update", "end sessions", "policies soon"]


def test_a_command_that_only_reads_updates_nothing(database: Database) -> None:
    CommandLine().main(["-c", "alembic.ini", "current"])
    assert database.did == []


async def _end_every_job() -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        await db.execute(text("DELETE FROM maintenance_jobs"))
        await db.commit()


async def _store_under_another_key() -> None:
    token = Fernet(Fernet.generate_key()).encrypt(b"{}").decode()
    async with one_off_session(WORKER_DATABASE_URL) as db:
        await db.execute(
            text(
                "INSERT INTO maintenance_jobs (id, kind, status, params, created_at) "
                "VALUES (gen_random_uuid(), 'agent_delete', 'done', :token, now())"
            ),
            {"token": token},
        )
        await db.commit()


def test_a_key_that_is_not_the_databases_updates_nothing(database: Database) -> None:
    """And ends no session: a running server goes on."""
    asyncio.run(_store_under_another_key())
    try:
        with pytest.raises(UnreadableEncryptedValuesException):
            _deploy()
    finally:
        asyncio.run(_end_every_job())
    assert database.did == []


def test_an_update_waits_for_another_run_to_end(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It ends every other session, and one that migrates would be cut off."""
    waited: list[list[str]] = []
    with another_run() as ends:

        async def between_tries(seconds: float) -> None:
            waited.append(list(database.did))
            ends()

        monkeypatch.setattr("asyncio.sleep", between_tries)
        _deploy()
    assert waited == [[]]
    assert database.did == ["update", "end sessions", "policies soon"]


def test_a_run_that_never_ends_is_not_waited_for_for_ever(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(migration_locks, "PATIENCE_SECONDS", 0)
    with (
        another_run(),
        pytest.raises(CommandError, match="another run still migrates it"),
    ):
        _deploy()
    assert database.did == []


async def test_the_updates_own_turn_outlives_the_sessions_it_ends(
    real_commits: None,
) -> None:
    await engine.dispose()
    async with (
        one_off_connection(WORKER_DATABASE_URL) as turn,
        one_off_connection(WORKER_DATABASE_URL) as server,
        one_off_session(WORKER_DATABASE_URL) as db,
    ):
        pid = await turn.scalar(text("SELECT pg_backend_pid()"))
        await server.execute(text("SELECT 1"))
        assert await TimescaleUpdateCRUD.end_other_sessions(db, pid) >= 1
        assert await turn.scalar(text("SELECT 1")) == 1
        with pytest.raises(DBAPIError):
            await server.execute(text("SELECT 1"))


def test_one_that_fails_stops_the_migrations_and_says_what_to_do(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrated = []
    monkeypatch.setattr(
        "alembic.runtime.environment.EnvironmentContext.run_migrations",
        lambda self, **kw: migrated.append(True),
    )
    database.fails = [FAILED_WITH]
    with pytest.raises(CommandError, match=r"^the database was not migrated: ") as said:
        _deploy()
    for word in (
        "TimescaleDB 2.22.1",
        "2.32.3",
        "could not extend file",
        "goes on running",
        update_service.UPDATE_COMMAND,
    ):
        assert word in str(said.value)
    assert database.did == ["update"]
    assert migrated == []


def test_a_busy_one_is_tried_again_and_then_named(database: Database) -> None:
    database.fails = [BUSY, BUSY]
    _deploy()
    assert database.did[:4] == ["update", "update", "update", "end sessions"]

    database.has = database.has._replace(installed="2.22.1")
    database.fails = [BUSY] * 1000
    with pytest.raises(CommandError, match="due to lock timeout"):
        _deploy()


def test_what_stands_in_its_way_is_named_with_what_removes_it(
    database: Database,
) -> None:
    refused = asyncpg.DuplicateTableError('relation "saved_privs" already exists')
    refused.detail = "view public.mine depends on view timescaledb_information.jobs"
    database.fails = [refused]
    database.blocked_by = [
        InTheWay("", "DROP TABLE _timescaledb_internal.saved_privs;"),
        InTheWay("time_bucket(text)", "DROP ROUTINE public.time_bucket(text);"),
    ]
    with pytest.raises(CommandError) as said:
        _deploy()
    for words in (
        'relation "saved_privs" already exists',
        "view public.mine depends on",
        "somebody did, as its database role",
        "DROP TABLE _timescaledb_internal.saved_privs;",
    ):
        assert words in str(said.value)
    # An operator's own, beside TimescaleDB's of the same name: the update takes that.
    assert "time_bucket" not in str(said.value)


def test_a_function_is_named_where_the_error_names_it(database: Database) -> None:
    refused = asyncpg.InvalidFunctionDefinitionError(
        "cannot change return type of existing function"
    )
    refused.hint = "Use DROP FUNCTION run_job(integer) first."
    database.fails = [refused]
    database.blocked_by = [
        InTheWay("run_job(integer)", "DROP ROUTINE public.run_job(integer);"),
        InTheWay("run_job(text)", "DROP ROUTINE public.run_job(text);"),
    ]
    with pytest.raises(
        CommandError, match=r"DROP ROUTINE public\.run_job\(integer\);"
    ) as said:
        _deploy()
    assert "run_job(text)" not in str(said.value)


@pytest.mark.parametrize("ours", [True, False], ids=["no superuser", "another host"])
def test_one_that_is_its_operators_to_update_is_named_and_migrated(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    ours: bool,
) -> None:
    # Not caplog: a migration sets logging up afresh.
    said: list[str] = []
    monkeypatch.setattr(
        update_service.logger, "warning", lambda message, **kw: said.append(message)
    )
    if ours:
        database.has = database.has._replace(may_update=False)
    else:
        monkeypatch.setattr(DatabaseSettings, "is_own", staticmethod(lambda url: False))
    _deploy()
    assert database.did == []
    (warning,) = said
    assert "operator's to update" in warning


async def test_the_versions_are_the_databases_own(real_commits: None) -> None:
    async with one_off_session(WORKER_DATABASE_URL) as db:
        has = await TimescaleUpdateCRUD.versions(db)
        assert has is not None
        assert has.installed == has.available
        assert has.may_update
        assert not await TimescaleUpdateCoreService.bring_up_to_date(
            WORKER_DATABASE_URL, own=True
        )


async def test_what_the_servers_role_made_under_the_updates_names_is_found(
    db: AsyncSession,
) -> None:
    """The names are read from the update's own script: here the one that would bring
    an older TimescaleDB to the suite's."""
    has = await TimescaleUpdateCRUD.versions(db)
    assert has is not None
    older = has._replace(installed="2.22.1")
    assert await TimescaleUpdateCRUD.in_the_way(db, older) == []
    for statement in (
        "CREATE TABLE public.made (t timestamptz NOT NULL)",
        "SELECT create_hypertable('public.made', 't')",
        # As any role with a table of its own can.
        "SELECT _timescaledb_functions.create_chunk('public.made', "
        """jsonb_build_object('t', ARRAY[1700000000000000, 1700604800000000]), """
        "'_timescaledb_internal', 'saved_privs')",
        "CREATE FUNCTION public.alter_job(j integer) RETURNS integer "
        "LANGUAGE sql AS 'SELECT 1'",
        """CREATE TYPE public."a'; $(id)" AS (n integer)""",
        """CREATE FUNCTION public.run_job(j public."a'; $(id)") RETURNS integer """
        "LANGUAGE sql AS 'SELECT 1'",
        "CREATE FUNCTION public.of_no_interest() RETURNS integer "
        "LANGUAGE sql AS 'SELECT 1'",
    ):
        await db.execute(text(statement))
    assert sorted(await TimescaleUpdateCRUD.in_the_way(db, older)) == [
        ("", "DROP TABLE _timescaledb_internal.saved_privs;"),
        ("alter_job(integer)", "DROP ROUTINE alter_job(integer);"),
        ("""run_job("a'; $(id)")""", "\\df+ public.run_job"),
    ]


async def test_only_a_failed_policy_is_brought_forward(db: AsyncSession) -> None:
    due = text(
        "SELECT job_id, next_start FROM _timescaledb_internal.bgw_job_stat "
        "WHERE job_id >= 1000 ORDER BY 1"
    )
    await db.execute(
        text(
            """
            INSERT INTO _timescaledb_internal.bgw_job_stat
            SELECT job_id, now(), now(), now() + interval '4 days', now(),
                   job_id % 2 = 0, 1, '0', '0', 1, 1, 0, 0, 0
            FROM timescaledb_information.jobs WHERE job_id >= 1000
            ON CONFLICT (job_id) DO UPDATE SET last_run_success = excluded.last_run_success,
                next_start = excluded.next_start, last_finish = excluded.last_finish
            """
        )
    )
    before = dict((await db.execute(due)).all())
    moved = await TimescaleUpdateCRUD.run_failed_policies_soon(db, timedelta(minutes=5))
    after = dict((await db.execute(due)).all())
    sooner = {job for job in after if after[job] < before[job]}
    assert sooner == {job for job in before if job % 2}
    assert moved == len(sooner) > 0


async def test_a_policy_of_somebody_elses_stops_nothing(db: AsyncSession) -> None:
    """One on a table that is not LuxSwirl's, in the same database."""
    await db.execute(
        text(
            """
            INSERT INTO _timescaledb_internal.bgw_job_stat
            SELECT job_id, now(), now(), now() + interval '4 days', '-infinity',
                   false, 1, '0', '0', 0, 1, 0, 1, 0
            FROM timescaledb_information.jobs WHERE job_id >= 1000
            ON CONFLICT (job_id) DO UPDATE SET last_run_success = false,
                next_start = excluded.next_start, last_finish = excluded.last_finish
            """
        )
    )
    await db.execute(text("CREATE ROLE owns_no_policy"))
    await db.execute(text("GRANT USAGE ON SCHEMA public TO owns_no_policy"))
    await db.execute(text("SET LOCAL ROLE owns_no_policy"))
    assert (
        await TimescaleUpdateCRUD.run_failed_policies_soon(db, timedelta(minutes=5))
        == 0
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("host", "own"),
    [("timescaledb", True), ("localhost", False), ("timescaledb.lan", False)],
)
def test_compose_ymls_own_database_is_known_by_its_name(host: str, own: bool) -> None:
    address = f"postgresql+asyncpg://luxswirl:x@{host}:5432/luxswirl"
    assert DatabaseSettings.is_own(address) is own


@pytest.mark.unit
@pytest.mark.parametrize(
    ("version", "than", "older"),
    [
        ("2.9.3", "2.22.1", True),
        ("2.22.1", "2.22.1", False),
        ("2.32.3", "2.32.1", False),
        ("2.32.3", "2.33.0-dev", True),
    ],
)
def test_versions_are_compared_by_number(version: str, than: str, older: bool) -> None:
    assert is_older(version, than) is older
