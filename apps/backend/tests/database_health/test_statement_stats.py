"""The slowest statements on the Database Health page, from pg_stat_statements."""

from __future__ import annotations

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
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

STATEMENTS = "/database-health/statements"
RESET = "/database-health/statements/reset"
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


async def _shown(db: AsyncSession, sort: StatementSort = StatementSort.MEAN) -> str:
    stats = await StatementStatsCoreService.overview(db, sort, limit=50_000)
    return "\n".join(row.statement for row in stats.statements)


async def test_the_slowest_statement_is_shown_with_its_figures(
    admin: AsyncClient, db: AsyncSession
) -> None:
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


async def test_a_password_in_a_statement_is_never_shown(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _run(db, "CREATE ROLE statement_probe PASSWORD 'hunter2secret'")
    raw = await db.scalar(
        text(
            "SELECT count(*) FROM pg_stat_statements WHERE query LIKE '%hunter2secret%'"
        )
    )
    assert raw, "the server keeps the password in the statement's text"
    # Every statement, so the role's is among them however fast it was.
    support = await StatementStatsCRUD.support(db)
    rows = await StatementStatsCRUD.slowest(db, support, StatementSort.MEAN, 5000)
    assert any("hunter2secret" in row.query for row in rows)

    stats = await StatementStatsCoreService.overview(db, StatementSort.MEAN, limit=5000)
    texts = [row.statement for row in stats.statements]
    assert "CREATE ROLE statement_probe PASSWORD '***'" in texts
    assert not any("hunter2secret" in shown for shown in texts)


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
    whole = (await admin.get(STATEMENTS)).text
    notes = ("ran out of room", "pg_read_all_stats", "pg_stat_statements_reset</code>")
    assert RESET in whole
    assert not any(note in whole for note in notes)

    support, since = StatementStatsCRUD.support, StatementStatsCRUD.counted_since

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


async def test_it_is_read_in_whatever_schema_it_sits(
    admin: AsyncClient, db: AsyncSession
) -> None:
    await _run(db, "DROP EXTENSION pg_stat_statements")
    await _run(db, 'CREATE SCHEMA "Its Own"')
    await _run(db, 'CREATE EXTENSION pg_stat_statements SCHEMA "Its Own"')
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
