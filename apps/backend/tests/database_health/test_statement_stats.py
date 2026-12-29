"""The slowest statements on the Database Health page, from pg_stat_statements."""

from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from _paths import REPO_ROOT
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.default_settings import STATEMENTS_COUNTED_SINCE
from app.crud.statement_stats_crud import (
    CountedSince,
    StatementStatsCRUD,
    StatementSupport,
)
from app.main import app
from app.models.enum_model import StatementSort
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.statement_stats_core_service import StatementStatsCoreService
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

pytestmark = pytest.mark.integration

STATEMENTS = "/database-health/statements"
RESET = "/database-health/statements/reset"
SECRET = "hunter2secret"
PIN = "4111222233334444"
_MIGRATION = REPO_ROOT / "alembic/versions/046_pg_stat_statements.py"


async def _client(db: AsyncSession, role: str) -> AsyncIterator[AsyncClient]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


@pytest_asyncio.fixture
async def admin(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    async for c in _client(db, "admin"):
        yield c


@pytest_asyncio.fixture(params=["editor", "viewer"])
async def non_admin(
    request: pytest.FixtureRequest, db: AsyncSession
) -> AsyncIterator[AsyncClient]:
    async for c in _client(db, request.param):
        yield c


async def _run(db: AsyncSession, statement: str) -> None:
    await db.execute(text(statement))


async def _nap(db: AsyncSession, table: str, seconds: float) -> None:
    """A statement of its own: PostgreSQL tells two apart by the tables they read, and
    neither by their constants nor by the names they give a column."""
    await _run(db, f"CREATE TEMP TABLE IF NOT EXISTS {table} AS SELECT 1 AS one")
    await _run(db, f"SELECT pg_sleep({seconds}) FROM {table}")


async def _afresh(db: AsyncSession) -> None:
    """The page shows the first few alone, and other tests ran slower statements here."""
    await StatementStatsCRUD.reset(db, await StatementStatsCRUD.support(db))


async def _shown(db: AsyncSession, sort: StatementSort = StatementSort.MEAN) -> str:
    stats = await StatementStatsCoreService.overview(db, sort, limit=50_000)
    return "\n".join(row.statement for row in stats.statements)


async def test_the_slowest_statement_is_shown_with_its_figures(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _afresh(db)
    for _ in range(3):
        await _nap(db, "nap", 0.1)
    stats = await StatementStatsCoreService.overview(db, StatementSort.MEAN)
    [nap] = [row for row in stats.statements if row.statement.endswith("FROM nap")]
    assert nap.statement == "SELECT pg_sleep($1) FROM nap"
    assert (nap.calls, nap.rows) == (3, 3)
    assert nap.mean_ms >= 100
    assert nap.total_ms == pytest.approx(nap.mean_ms * 3)

    page = await admin.get(STATEMENTS, params={"sort": "mean"})
    assert page.status_code == 200, page.text[:400]
    assert "SELECT pg_sleep($1) FROM nap" in page.text


async def test_the_two_orders(db: AsyncSession) -> None:
    await _nap(db, "once", 0.3)
    for _ in range(12):
        await _nap(db, "often", 0.05)

    async def order(sort: StatementSort) -> list[str]:
        slept = [s for s in (await _shown(db, sort)).splitlines() if "pg_sleep" in s]
        names = [statement.split()[-1] for statement in slept]
        return [name for name in names if name in ("once", "often")]

    assert await order(StatementSort.MEAN) == ["once", "often"]
    assert await order(StatementSort.TOTAL) == ["often", "once"]


# Commands PostgreSQL takes and keeps as they were typed: how each is shown.
KEPT_AS_TYPED = {
    f"CREATE ROLE statement_probe PASSWORD '{SECRET}'": "CREATE ROLE",
    f"CREATE ROLE statement_probe -- why\rPASSWORD 'x\n{SECRET}'": "CREATE ROLE",
    f"DO $$ BEGIN PERFORM '{SECRET}'; END $$": "DO",
}
# Those it takes the constants out of: from PostgreSQL 18 on a SET, and any statement it
# plans, two of which make a table here.
TAKEN_OUT = {
    f"ALTER ROLE CURRENT_USER SET my.jwt_secret TO {SECRET}": "ALTER ROLE",
    f"SET my.token TO {SECRET}": "SET",
    f'SET my.token TO "{SECRET}"': "SET",
    f"SET my.pin TO {PIN}": "SET",
    f"SET my.pin = {PIN}": "SET",
    f"/* SELECT */ SET my.token = {SECRET}": "SET",
    f"CREATE TEMP TABLE made AS SELECT '{SECRET}' AS a, {PIN} AS b": "CREATE TABLE",
    f"SELECT '{SECRET}' AS a, {PIN} AS b INTO TEMP made": (
        "SELECT $1 AS a, $2 AS b INTO TEMP made"
    ),
}


@pytest.mark.parametrize(("typed", "shown"), (KEPT_AS_TYPED | TAKEN_OUT).items())
async def test_what_the_server_keeps_of_a_command_is_not_shown(
    db: AsyncSession, typed: str, shown: str
) -> None:
    await _afresh(db)
    await (await db.connection()).exec_driver_sql(typed)
    support = await StatementStatsCRUD.support(db)
    kept = await StatementStatsCRUD.slowest(db, support, StatementSort.MEAN, 50_000)
    held = [row.query for row in kept if row.query and _holds(row.query)]
    assert bool(held) is (typed in KEPT_AS_TYPED)

    stats = await StatementStatsCoreService.overview(db, StatementSort.MEAN, 50_000)
    texts = [row.statement for row in stats.statements]
    assert shown in texts
    assert not [each for each in texts if _holds(each)]


def _holds(shown: str) -> bool:
    return SECRET in shown or PIN in shown


async def test_a_statement_running_as_the_figures_are_dropped_shows_no_value(
    real_commits: None,
) -> None:
    """PostgreSQL then stores it as it was typed, its constants in it."""
    own = create_async_engine(WORKER_DATABASE_URL)
    typed = (
        f"SELECT pg_sleep(3), '{SECRET}' FROM (VALUES ({PIN})) AS v(pin) "
        f"WHERE pin = {PIN}"
    )
    try:
        async with own.connect() as conn, AsyncSession(own) as db:
            support = await StatementStatsCRUD.support(db)
            running = asyncio.create_task(conn.exec_driver_sql(typed))
            asleep = text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep' "
                "AND datname = current_database()"
            )
            async with asyncio.timeout(20):
                while not await db.scalar(asleep):
                    await asyncio.sleep(0.05)
            await StatementStatsCRUD.reset(db, support)
            await running
            # It is counted as it is closed, which the driver leaves to what comes next.
            await conn.rollback()
            kept = await StatementStatsCRUD.slowest(
                db, support, StatementSort.MEAN, 50_000
            )
            shown = await _shown(db)
    finally:
        await own.dispose()
    assert typed in [row.query for row in kept]
    assert "SELECT pg_sleep(***), '***' FROM (VALUES (***)) AS v(pin)" in shown
    assert not _holds(shown)


async def test_another_databases_statements_are_not_shown(db: AsyncSession) -> None:
    """The view holds those of every database of the server."""
    support = await StatementStatsCRUD.support(db)
    others = await db.scalar(
        text(
            "SELECT count(*) FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid "
            "WHERE d.datname <> current_database()"
        )
    )
    mine = await db.scalar(
        text(
            "SELECT count(DISTINCT queryid) FROM pg_stat_statements s "
            "JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = current_database()"
        )
    )
    assert others, "the suite's server runs statements in other databases too"
    rows = await StatementStatsCRUD.slowest(db, support, StatementSort.TOTAL, 100_000)
    assert mine <= len(rows) <= mine + 3


async def test_starting_afresh_empties_the_figures_and_says_since_when(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _nap(db, "before_the_reset", 0.2)
    before = await StatementStatsCoreService.overview(db, StatementSort.MEAN)
    assert "before_the_reset" in await _shown(db)
    now = await db.scalar(text("SELECT clock_timestamp()"))
    others = text(
        "SELECT count(*) FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid "
        "WHERE d.datname = 'postgres'"
    )
    held = await db.scalar(others)
    assert held, "the server's own start ran statements in another database"

    answer = await admin.post(RESET, params={"sort": "mean"})

    assert answer.status_code == 200, answer.text[:400]
    assert "before_the_reset" not in answer.text
    assert "showToast" in answer.headers["HX-Trigger"]
    after = await StatementStatsCoreService.overview(db, StatementSort.MEAN)
    assert "before_the_reset" not in await _shown(db)
    assert before.since is not None
    assert after.since is not None
    assert before.since < now <= after.since
    # Another database's figures are not this one's to throw away.
    assert await db.scalar(others) == held

    # A second time moves it on, and the record is no setting.
    await admin.post(RESET)
    again = await StatementStatsCoreService.overview(db, StatementSort.MEAN)
    assert again.since is not None
    assert again.since > after.since
    listed = await SettingsCoreService.list_settings(db)
    assert STATEMENTS_COUNTED_SINCE not in {setting.key for setting in listed}


async def test_the_figures_of_a_database_made_later_start_with_it(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore makes the database again: what the server counted before is not its."""
    made = await db.scalar(text("SELECT clock_timestamp()"))

    async def _made(_db: AsyncSession) -> Any:
        return made

    monkeypatch.setattr(StatementStatsCRUD, "database_made_at", _made)
    stats = await StatementStatsCoreService.overview(db, StatementSort.TOTAL)
    assert stats.since == made


async def test_the_database_says_when_it_was_made(db: AsyncSession) -> None:
    made = await StatementStatsCRUD.database_made_at(db)
    now = await db.scalar(text("SELECT clock_timestamp()"))
    assert made is not None
    assert now - timedelta(days=1) < made < now


async def test_only_an_admin_reads_or_resets_them(
    non_admin: AsyncClient, db: AsyncSession
) -> None:
    await _nap(db, "kept_from_them", 0.1)
    read = await non_admin.get(STATEMENTS)
    assert read.status_code == 307
    assert "admin_required" in read.headers["location"]
    reset = await non_admin.post(RESET)
    assert reset.status_code == 303
    assert "kept_from_them" in await _shown(db)


async def test_the_page_asks_for_them(admin: AsyncClient) -> None:
    for path in ("/database-health", "/database-health/refresh"):
        page = await admin.get(path)
        assert f'hx-get="{STATEMENTS}"' in page.text


async def test_a_long_statement_opens_whole(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _afresh(db)
    columns = ", ".join(f"one + {n} AS column_{n}" for n in range(20))
    await _run(db, "CREATE TEMP TABLE long_one AS SELECT 1 AS one")
    await _run(db, f"SELECT pg_sleep(0.3), {columns} FROM long_one")
    page = (await admin.get(STATEMENTS, params={"sort": "mean"})).text
    [shown] = [part for part in page.split("<details>") if "FROM long_one" in part]
    summary, whole = shown.split("</summary>")
    assert "SELECT pg_sleep($1), one + $2 AS column_0" in summary
    assert summary.rstrip().endswith("…")
    assert "AS column_19 FROM long_one" in whole


async def test_the_page_says_what_the_figures_leave_out(
    admin: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that ran out of room, and a role of an operator's own server."""
    support, since = StatementStatsCRUD.support, StatementStatsCRUD.counted_since

    async def _kept_all(db: AsyncSession, there: StatementSupport) -> CountedSince:
        return (await since(db, there))._replace(dropped=0)

    monkeypatch.setattr(StatementStatsCRUD, "counted_since", _kept_all)
    whole = (await admin.get(STATEMENTS)).text
    notes = ("ran out of room", "role alone", "pg_stat_statements_reset</code>")
    assert RESET in whole
    assert not any(note in whole for note in notes)

    async def _less(db: AsyncSession) -> StatementSupport:
        return (await support(db))._replace(may_reset=False, reads_all=False)

    async def _dropped(db: AsyncSession, there: StatementSupport) -> CountedSince:
        return (await since(db, there))._replace(dropped=3)

    monkeypatch.setattr(StatementStatsCRUD, "support", _less)
    monkeypatch.setattr(StatementStatsCRUD, "counted_since", _dropped)
    page = (await admin.get(STATEMENTS)).text
    assert all(note in page for note in notes)
    assert RESET not in page
    assert (await admin.post(RESET)).headers["HX-Reswap"] == "none"


# ── A database without it ────────────────────────────────────────────────────


async def _says(admin: AsyncClient) -> str:
    answer = await admin.get(STATEMENTS)
    assert answer.status_code == 200, answer.text[:400]
    assert (await admin.get("/database-health")).status_code == 200
    return answer.text


async def test_a_server_that_does_not_load_it_says_what_to_do(
    admin: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = StatementStatsCRUD.support

    async def _support(db: AsyncSession) -> StatementSupport:
        return (await real(db))._replace(loaded=False)

    monkeypatch.setattr(StatementStatsCRUD, "support", _support)
    said = await _says(admin)
    assert "shared_preload_libraries" in said
    assert "CREATE EXTENSION" not in said
    assert RESET not in said
    refused = await admin.post(RESET)
    assert refused.headers["HX-Reswap"] == "none"
    assert "shared_preload_libraries" in refused.headers["HX-Trigger"]


async def test_a_database_it_was_not_created_in_says_what_to_do(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _run(db, "DROP EXTENSION pg_stat_statements")
    said = await _says(admin)
    assert "CREATE EXTENSION pg_stat_statements" in said
    assert "shared_preload_libraries" not in said
    assert (await admin.post(RESET)).headers["HX-Reswap"] == "none"


async def test_an_extension_from_before_a_postgresql_upgrade_says_what_to_do(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _run(db, "DROP EXTENSION pg_stat_statements")
    await _run(db, "CREATE EXTENSION pg_stat_statements VERSION '1.8'")
    assert "ALTER EXTENSION pg_stat_statements UPDATE" in await _says(admin)


@pytest.mark.parametrize(
    "schema", ["monitoring", "Its Own", "Monitoring", "user", "stats_", "_stats"]
)
async def test_it_is_read_and_reset_in_whatever_schema_it_sits(
    admin: AsyncClient, db: AsyncSession, schema: str
) -> None:
    await _run(db, "DROP EXTENSION pg_stat_statements")
    await _run(db, f'CREATE SCHEMA "{schema}"')
    await _run(db, f'CREATE EXTENSION pg_stat_statements SCHEMA "{schema}"')
    await _afresh(db)
    await _nap(db, "elsewhere", 0.1)
    assert "elsewhere" in await _says(admin)
    assert (await admin.post(RESET)).status_code == 200
    assert "elsewhere" not in await _shown(db)


async def test_a_role_that_may_not_read_the_text_or_reset_is_told_so(
    db: AsyncSession,
) -> None:
    """An operator's own server, whose role for LuxSwirl is no superuser."""
    await _nap(db, "of_another_role", 0.1)
    await _run(db, "CREATE ROLE statement_reader")
    await _run(db, "GRANT USAGE ON SCHEMA public TO statement_reader")
    await _run(db, "GRANT SELECT ON settings TO statement_reader")
    await _run(db, "SET LOCAL ROLE statement_reader")
    stats = await StatementStatsCoreService.overview(db, StatementSort.MEAN)
    await _run(db, "RESET ROLE")
    assert not stats.may_reset
    assert not stats.reads_all
    assert stats.since is not None
    texts = [row.statement for row in stats.statements]
    assert "(another role's statement)" in texts
    assert not any("of_another_role" in shown for shown in texts)
    assert not any("insufficient" in shown for shown in texts)


async def test_a_view_the_database_refuses_costs_the_figures_alone(
    admin: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _refused(db: AsyncSession, *_: Any) -> Any:
        await db.execute(text("SELECT * FROM no_such_view"))

    monkeypatch.setattr(StatementStatsCRUD, "slowest", _refused)
    assert "could not be read" in await _says(admin)
    assert await db.scalar(text("SELECT 1")) == 1


# ── The migration ────────────────────────────────────────────────────────────


async def _migrate(db: AsyncSession, step: str) -> None:
    spec = importlib.util.spec_from_file_location("rev", _MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(session: Any) -> None:
        with Operations.context(MigrationContext.configure(session.connection())):
            getattr(module, step)()

    await db.run_sync(run)


async def _created(db: AsyncSession) -> int:
    return await db.scalar(
        text("SELECT count(*) FROM pg_extension WHERE extname = 'pg_stat_statements'")
    )


async def test_the_migration_creates_it_and_goes_back(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _migrate(db, "upgrade")  # one an operator created already
    assert await _created(db) == 1
    await admin.post(RESET)
    await _migrate(db, "downgrade")
    # It may be the operator's own, and the release before runs with it there.
    assert await _created(db) == 1
    left = text("SELECT count(*) FROM settings WHERE key = :key")
    assert await db.scalar(left, {"key": STATEMENTS_COUNTED_SINCE}) == 0
    await _run(db, "DROP EXTENSION pg_stat_statements")
    await _migrate(db, "upgrade")
    assert await _created(db) == 1


async def test_a_role_that_may_not_create_it_migrates_all_the_same(
    db: AsyncSession,
) -> None:
    await _run(db, "DROP EXTENSION pg_stat_statements")
    await _run(db, "CREATE ROLE statement_migrator")
    await _run(db, "SET LOCAL ROLE statement_migrator")
    await _migrate(db, "upgrade")
    await _run(db, "RESET ROLE")
    assert await _created(db) == 0
