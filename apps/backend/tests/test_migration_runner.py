"""How alembic's `env.py` runs the migrations: each revision has its own time to get past
what holds its tables, an autovacuum gives way to it, two runs take turns, and one that
is cut off is finished by the next."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import CommandLine, Config
from app.db.database import engine
from cryptography.fernet import Fernet
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.another_run import another_run
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.integration

ENV = Path("alembic/env.py")
URL = make_url(WORKER_DATABASE_URL)
# As the server's own role may be: no superuser, and the owner of its tables.
PLAIN = f"plain_{URL.database}"
LIMIT = 60
# Longer than a migration waits for a lock, and shorter than its next try.
HELD = 2.5
TRIED_AGAIN = "gave up waiting for a lock"


async def _admin(*statements: str) -> None:
    async with engine.connect() as c:
        c = await c.execution_options(isolation_level="AUTOCOMMIT")
        for statement in statements:
            await c.execute(text(statement))


@pytest_asyncio.fixture
async def small(real_commits: None) -> AsyncIterator[AsyncEngine]:
    """A schema of its own in this worker's database, as the plain role that owns it."""
    where = f'ALTER ROLE {PLAIN} IN DATABASE "{URL.database}"'
    await _admin(
        "DROP SCHEMA IF EXISTS small CASCADE",
        f"CREATE ROLE {PLAIN} LOGIN PASSWORD 'plain'",
        f"CREATE SCHEMA small AUTHORIZATION {PLAIN}",
        # What the encryption key is judged on before a migration.
        f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {PLAIN}",
        f"{where} SET search_path = small, public",
        # A version table of its own, or alembic reads the one in public.
        "CREATE TABLE small.alembic_version (version_num varchar(32) PRIMARY KEY)",
        f"ALTER TABLE small.alembic_version OWNER TO {PLAIN}",
    )
    plain = create_async_engine(URL.set(username=PLAIN, password="plain"))
    try:
        yield plain
    finally:
        await plain.dispose()
        await _admin(
            "DROP SCHEMA small CASCADE", f"DROP OWNED BY {PLAIN}", f"DROP ROLE {PLAIN}"
        )


def _env(tmp: Path, patience: float | None, url: str) -> None:
    """This repo's own env.py in `tmp`, with no revision, for the database at `url`: ""
    is the one of the settings."""
    source = ENV.read_text()
    if patience is not None:
        source = (
            "from app.db import migration_locks\n"
            f"migration_locks.PATIENCE_SECONDS = {patience}\n{source}"
        )
    (tmp / "versions").mkdir()
    (tmp / "env.py").write_text(source)
    (tmp / "alembic.ini").write_text(
        f"[alembic]\nscript_location = {tmp}\nprepend_sys_path = .\n"
        f"path_separator = os\n{url and f'sqlalchemy.url = {url}'}\n"
    )


def _chain(
    small: AsyncEngine, tmp: Path, bodies: list[str], patience: float | None = None
) -> Config:
    """This repo's own env.py over revisions r1, r2, ... that each run one of `bodies`.
    With `patience`, for a run in a process of its own, a revision is tried so many
    seconds."""
    _env(tmp, patience, small.url.render_as_string(hide_password=False))
    for n, body in enumerate(bodies, 1):
        down = f"'r{n - 1}'" if n > 1 else "None"
        (tmp / "versions" / f"r{n}.py").write_text(
            f"from alembic import op\nrevision = 'r{n}'\ndown_revision = {down}\n"
            f"def upgrade():\n    op.execute({body!r})\n"
        )
    return Config(str(tmp / "alembic.ini"))


async def _run(tmp: Path, *typed: str) -> tuple[int, str]:
    """`alembic upgrade head`, or what is `typed`, as a deploy runs it, in a process of
    its own."""
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "alembic", "-c", str(tmp / "alembic.ini")),
        *(typed or ("upgrade", "head")),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=dict(os.environ),
    )
    said, _ = await asyncio.wait_for(process.communicate(), LIMIT)
    return process.returncode or 0, said.decode()


async def _scalar(small: AsyncEngine, statement: str) -> Any:
    async with small.connect() as c:
        return await c.scalar(text(statement))


async def _at(small: AsyncEngine) -> str | None:
    version: str | None = await _scalar(
        small, "SELECT version_num FROM small.alembic_version"
    )
    return version


async def _until(found: Callable[[], Awaitable[Any]]) -> Any:
    give_up_at = time.monotonic() + LIMIT
    while not (value := await found()):
        assert time.monotonic() < give_up_at, "it never came"
        await asyncio.sleep(0.05)
    return value


async def test_each_revision_has_its_own_time_to_be_tried(
    small: AsyncEngine, tmp_path: Path
) -> None:
    """The first misses its lock once; the last, much later, does too."""
    async with small.begin() as c:
        await c.execute(text("CREATE TABLE a (i int)"))
        await c.execute(text("CREATE TABLE b (i int)"))
    _chain(
        small,
        tmp_path,
        [
            "ALTER TABLE a ADD COLUMN x int",
            "SELECT pg_sleep(4)",
            "ALTER TABLE b ADD COLUMN x int",
        ],
        patience=3.0,
    )

    async def hold(table: str) -> None:
        async with small.begin() as c:
            await c.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))

            async def waited_for() -> Any:
                return await _scalar(
                    small,
                    "SELECT 1 FROM pg_locks WHERE NOT granted"
                    f" AND relation = 'small.{table}'::regclass",
                )

            await _until(waited_for)
            await asyncio.sleep(HELD)

    holders = [asyncio.create_task(hold(table)) for table in ("a", "b")]
    try:
        code, said = await _run(tmp_path)
    finally:
        for holder in holders:
            holder.cancel()
        await asyncio.gather(*holders, return_exceptions=True)

    assert code == 0, said
    assert said.count(TRIED_AGAIN) == 2
    assert await _at(small) == "r3"


async def test_a_table_never_free_ends_the_run_with_what_to_do(
    small: AsyncEngine, tmp_path: Path
) -> None:
    async with small.begin() as c:
        await c.execute(text("CREATE TABLE a (i int)"))
    _chain(
        small,
        tmp_path,
        ["CREATE TABLE made (i int)", "ALTER TABLE a ADD COLUMN x int"],
        patience=4.0,
    )

    async with small.begin() as c:
        await c.execute(text("LOCK TABLE a IN ROW EXCLUSIVE MODE"))
        code, said = await _run(tmp_path)
    kept = await _at(small)
    again, _ = await _run(tmp_path)

    assert code == 4
    assert said.count(TRIED_AGAIN) >= 2
    # The last a deploy shows of it.
    last = "\n".join(said.splitlines()[-3:])
    assert "run the same command again" in last
    assert "not wholly migrated" in last
    assert kept == "r1"
    assert again == 0
    assert await _at(small) == "r2"


BLOCK = "    with op.get_context().autocommit_block():\n"
CHANGE_A = "        op.execute('ALTER TABLE a ADD COLUMN x int')\n"
IN_PARTS = f"{BLOCK}        op.execute('CREATE TABLE half (i int)')\n{CHANGE_A}"
# What the block commits as it is entered.
PART_BEFORE = f"    op.execute('CREATE TABLE half (i int)')\n{BLOCK}{CHANGE_A}"
ONLY_READ = (
    "    op.execute('SELECT 1')\n"
    f"{BLOCK}        op.execute('SELECT count(*) FROM pg_class')\n{CHANGE_A}"
)


@pytest.mark.parametrize(
    ("typed", "revision", "ends_with", "last"),
    [
        (("upgrade", "head"), "", 3, "No migration was done"),
        (("upgrade", "+1"), "", 3, "No migration was done"),
        (("downgrade", "-1"), "", 3, "No migration was done"),
        (("upgrade", "+1"), IN_PARTS, 4, "not wholly migrated"),
        (("downgrade", "-1"), IN_PARTS, 4, "step back that finished is kept"),
        (("upgrade", "+1"), PART_BEFORE, 4, "not wholly migrated"),
        (("upgrade", "+1"), ONLY_READ, 3, "No migration was done"),
        (("downgrade", "-1"), ONLY_READ, 3, "No migration was done"),
    ],
    ids=[
        "on",
        "one-on",
        "one-back",
        "part-of-one-on",
        "part-of-one-back",
        "part-before-the-block",
        "only-read-on",
        "only-read-back",
    ],
)
async def test_a_run_that_did_nothing_says_so_and_ends_with_a_status_of_its_own(
    small: AsyncEngine,
    tmp_path: Path,
    typed: tuple[str, ...],
    revision: str,
    ends_with: int,
    last: str,
) -> None:
    """setup.sh knows it by that. One step is not tried again, and is told so in words
    that are true of it."""
    _chain(small, tmp_path, ["SELECT 1"] * 2, patience=1.0)
    body = revision or "    op.execute('ALTER TABLE a ADD COLUMN x int')\n"
    (tmp_path / "versions" / "r2.py").write_text(
        "from alembic import op\nrevision = 'r2'\ndown_revision = 'r1'\n"
        f"def upgrade():\n{body}def downgrade():\n{body}"
    )
    start = "r2" if typed[0] == "downgrade" else "r1"
    async with small.begin() as c:
        await c.execute(text("CREATE TABLE a (i int)"))
        await c.execute(text(f"INSERT INTO alembic_version VALUES ('{start}')"))

    async with small.begin() as c:
        await c.execute(text("LOCK TABLE a IN ROW EXCLUSIVE MODE"))
        code, said = await _run(tmp_path, *typed)

    assert (code, await _at(small)) == (ends_with, start), said
    ended = "\n".join(said.splitlines()[-3:])
    assert last in ended
    assert "run the same command again" in ended
    assert ("may not start" in ended) is (ends_with == 4 and typed[0] == "upgrade")


REFUSED = "RAISE EXCEPTION 'could not write';"
# As a lock that was not had: the revision is tried again.
REFUSED_AS_A_LOCK = "RAISE EXCEPTION 'could not lock' USING ERRCODE = '55P03';"
LOST = "PERFORM pg_terminate_backend(pg_backend_pid()); PERFORM pg_sleep(5);"
NOTHING_DONE = "No migration was done"
NOT_KNOWN = "cannot be told"


async def _at_the_commit(small: AsyncEngine, act: str, of: str) -> None:
    """Have `act` run as the revision that leaves the database at `of` commits."""
    async with small.begin() as c:
        for statement in (
            "CREATE FUNCTION small.at_commit() RETURNS trigger LANGUAGE plpgsql AS"
            f" $$ BEGIN {act} RETURN NULL; END $$",
            "CREATE CONSTRAINT TRIGGER at_commit AFTER INSERT OR UPDATE"
            " ON small.alembic_version DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
            f" WHEN (NEW.version_num = '{of}') EXECUTE FUNCTION small.at_commit()",
        ):
            await c.execute(text(statement))


@pytest.mark.parametrize(
    ("typed", "act", "of", "ends_with", "ends_at", "last"),
    [
        (("upgrade", "head"), REFUSED, "r3", 3, "r2", NOTHING_DONE),
        (("downgrade", "-1"), REFUSED, "r1", 3, "r2", NOTHING_DONE),
        (("upgrade", "head"), REFUSED_AS_A_LOCK, "r3", 3, "r2", NOTHING_DONE),
        (("upgrade", "head"), LOST, "r3", 5, "r2", NOT_KNOWN),
        (("downgrade", "-1"), LOST, "r1", 5, "r2", NOT_KNOWN),
        (("upgrade", "head"), REFUSED, "r4", 4, "r3", "not wholly migrated"),
        (("upgrade", "head"), LOST, "r4", 4, "r3", "not wholly migrated"),
    ],
    ids=[
        "refused-on",
        "refused-back",
        "refused-as-a-lock",
        "lost-on",
        "lost-back",
        "second-refused",
        "second-lost",
    ],
)
async def test_a_migration_is_done_only_once_its_commit_has_returned(
    small: AsyncEngine,
    tmp_path: Path,
    typed: tuple[str, ...],
    act: str,
    of: str,
    ends_with: int,
    ends_at: str,
    last: str,
) -> None:
    _chain(small, tmp_path, ["SELECT 1"] * 4, patience=1.0)
    for revision in (tmp_path / "versions").iterdir():
        revision.write_text(revision.read_text() + "def downgrade():\n    pass\n")
    async with small.begin() as c:
        await c.execute(text("INSERT INTO alembic_version VALUES ('r2')"))
    await _at_the_commit(small, act, of)

    code, said = await _run(tmp_path, *typed)

    assert (code, await _at(small)) == (ends_with, ends_at), said
    ended = "\n".join(said.splitlines()[-3:])
    assert last in ended
    assert (NOTHING_DONE in ended) is (ends_with == 3)
    assert (NOT_KNOWN in ended) is (ends_with == 5)


async def test_a_statement_lost_where_each_commits_itself_leaves_it_open(
    small: AsyncEngine, tmp_path: Path
) -> None:
    config = _chain(small, tmp_path, ["SELECT 1"] * 2)
    await asyncio.to_thread(command.upgrade, config, "r1")
    (tmp_path / "versions" / "r2.py").write_text(
        "from alembic import op\nrevision = 'r2'\ndown_revision = 'r1'\n"
        f"def upgrade():\n{BLOCK}"
        f"        op.execute({f'DO $$ BEGIN {LOST} END $$'!r})\n"
    )
    code, said = await _run(tmp_path)
    assert (code, await _at(small)) == (5, "r1"), said
    assert NOT_KNOWN in "\n".join(said.splitlines()[-3:])


async def test_a_revision_that_is_not_there_is_said_to_change_nothing(
    small: AsyncEngine, tmp_path: Path
) -> None:
    _chain(small, tmp_path, ["SELECT 1"])
    code, said = await _run(tmp_path, "upgrade", "nosuch")
    assert code == 3
    assert "Can't locate revision" in said.splitlines()[-1]
    assert "No migration was done" in said.splitlines()[-1]


async def test_a_database_a_newer_release_migrated_ends_with_a_status_of_its_own(
    small: AsyncEngine, tmp_path: Path
) -> None:
    """The server starts on it, so backup.sh goes on from a restore of one."""
    _chain(small, tmp_path, ["SELECT 1"])
    async with small.begin() as c:
        await c.execute(text("INSERT INTO alembic_version VALUES ('of_a_newer_one')"))
    code, said = await _run(tmp_path)
    assert (code, await _at(small)) == (6, "of_a_newer_one"), said
    assert "Can't locate revision" in said.splitlines()[-1]
    # A downgrade fails there too, and nothing goes on from it.
    code, said = await _run(tmp_path, "downgrade", "r1")
    assert code == 3, said


async def test_an_upgrade_that_fails_otherwise_is_never_said_to_be_of_a_newer_one(
    small: AsyncEngine, tmp_path: Path
) -> None:
    """A revision nobody has, asked for by name, where the database is this build's."""
    _chain(small, tmp_path, ["SELECT 1"])
    async with engine.connect() as c:
        own = await c.scalar(text("SELECT version_num FROM public.alembic_version"))
    async with small.begin() as c:
        await c.execute(text(f"INSERT INTO alembic_version VALUES ('{own}')"))
    code, said = await _run(tmp_path, "upgrade", "nosuch")
    assert code == 3, said


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("SECURITY__FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode()[:-4]),
        ("DATABASE__URL", "postgresql+asyncpg://luxswirl:pl4nted@b@timescaledb/x"),
    ],
    ids=["a-key-cut-short", "a-raw-at-sign"],
)
async def test_a_setting_that_is_refused_ends_with_neither_status(
    small: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    value: str,
) -> None:
    """env.py is not read by then, so nothing says what the run did: setup.sh takes any
    status but its two for that."""
    _chain(small, tmp_path, ["SELECT 1"])
    monkeypatch.setenv(setting, value)
    code, said = await _run(tmp_path)
    assert code not in (0, 3, 4)
    assert value not in said
    assert await _at(small) is None


async def test_a_run_that_gives_up_on_another_says_that_it_waits(
    real_commits: None, tmp_path: Path
) -> None:
    """At whatever level the server logs: setup.sh shows that line."""
    _env(tmp_path, patience=2.0, url="")
    with another_run(), pytest.MonkeyPatch.context() as patched:
        patched.setenv("DATABASE__URL", WORKER_DATABASE_URL)
        patched.setenv("LOG__LEVEL", "ERROR")
        code, said = await _run(tmp_path)
    assert code == 3
    assert "Another run migrates this database" in said
    assert "Nothing was changed" in said.splitlines()[-1]


async def test_an_autovacuum_gives_way_to_a_migration(
    small: AsyncEngine, tmp_path: Path
) -> None:
    config = _chain(small, tmp_path, ["ALTER TABLE big ADD COLUMN x int"])
    async with small.begin() as c:
        await c.execute(
            text(
                "CREATE TABLE big (i int, t text) WITH (autovacuum_vacuum_cost_delay=100,"
                " autovacuum_vacuum_cost_limit=1, autovacuum_vacuum_threshold=1,"
                " autovacuum_vacuum_scale_factor=0)"
            )
        )
        await c.execute(
            text(
                "INSERT INTO big SELECT g, repeat('x', 500)"
                " FROM generate_series(1, 100000) g"
            )
        )
    async with small.begin() as c:
        await c.execute(text("DELETE FROM big WHERE i % 2 = 0"))
    await _admin(
        "ALTER SYSTEM SET autovacuum_naptime = '1s'", "SELECT pg_reload_conf()"
    )

    async def worker() -> Any:
        async with engine.connect() as c:
            return await c.scalar(
                text(
                    "SELECT pid FROM pg_locks JOIN pg_stat_activity USING (pid)"
                    " WHERE relation = 'small.big'::regclass AND granted"
                    " AND mode = 'ShareUpdateExclusiveLock'"
                    " AND backend_type = 'autovacuum worker'"
                )
            )

    run = None
    try:
        await _until(worker)
        run = asyncio.create_task(asyncio.to_thread(command.upgrade, config, "head"))
        done, _ = await asyncio.wait({run}, timeout=25)
        assert done, "the autovacuum is still at work, and the migration waits"
        await run
    finally:
        await _admin("ALTER SYSTEM RESET autovacuum_naptime", "SELECT pg_reload_conf()")
        if run is not None and not run.done():
            if pid := await worker():
                await _admin(f"SELECT pg_terminate_backend({pid})")
            await asyncio.wait({run}, timeout=LIMIT)
    assert await _at(small) == "r1"


async def test_two_runs_at_once_take_turns(small: AsyncEngine, tmp_path: Path) -> None:
    _chain(
        small,
        tmp_path,
        [
            "CREATE TABLE one (i int)",
            "SELECT pg_sleep(3)",
            "CREATE TABLE two (i int)",
        ],
    )

    runs = await asyncio.gather(_run(tmp_path), _run(tmp_path))

    assert [code for code, _ in runs] == [0, 0], runs
    assert sum("is running, waiting" in said for _, said in runs) == 1
    assert await _at(small) == "r3"


async def test_a_run_whose_database_goes_away_is_finished_by_the_next(
    small: AsyncEngine, tmp_path: Path
) -> None:
    _chain(
        small,
        tmp_path,
        [
            "CREATE TABLE one (i int)",
            "CREATE TABLE two AS SELECT pg_sleep(3)::text AS slept",
            "CREATE TABLE three (i int)",
        ],
    )

    async def sleeping() -> Any:
        async with engine.connect() as c:
            return await c.scalar(
                text(
                    f"SELECT pid FROM pg_stat_activity WHERE usename = '{PLAIN}'"
                    " AND query LIKE 'CREATE TABLE two%' AND state = 'active'"
                )
            )

    run = asyncio.create_task(_run(tmp_path))
    pid = await _until(sleeping)
    # What a restart of the database does to each connection.
    await _admin(f"SELECT pg_terminate_backend({pid})")
    code, said = await run
    kept = await _at(small)
    again, said_again = await _run(tmp_path)

    assert code != 0
    assert "run the same command again" in "\n".join(said.splitlines()[-3:])
    assert kept == "r1"
    assert again == 0, said_again
    assert await _at(small) == "r3"


@pytest.mark.parametrize(
    ("start", "typed", "ends_at"),
    [
        ("r4", ("downgrade", "-1"), "r3"),
        ("r4", ("downgrade", "r2"), "r2"),
        ("r4", ("downgrade", "-2"), None),
        ("r1", ("upgrade", "+2"), None),
    ],
    ids=["one-back", "back-to-a-name", "two-back", "two-on"],
)
async def test_several_steps_from_here_are_refused(
    small: AsyncEngine,
    tmp_path: Path,
    start: str,
    typed: tuple[str, ...],
    ends_at: str | None,
) -> None:
    """A run that missed a lock after the first of them counts them again from there."""
    config = _chain(small, tmp_path, ["SELECT 1"] * 4)
    for revision in (tmp_path / "versions").iterdir():
        revision.write_text(revision.read_text() + "def downgrade():\n    pass\n")
    await asyncio.to_thread(command.upgrade, config, start)
    line = CommandLine()
    config.cmd_opts = line.parser.parse_args(typed)
    run = asyncio.to_thread(line.run_cmd, config, config.cmd_opts)
    if ends_at is None:
        with pytest.raises(SystemExit):
            await run
    else:
        await run
    assert await _at(small) == (ends_at or start)
