"""A schema of its own, and this repo's own `alembic/env.py` over revisions a test writes,
for the tests of how a deploy migrates."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest_asyncio
from alembic.config import Config
from app.db.database import engine
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from fixtures._db_url import WORKER_DATABASE_URL

ENV = Path("alembic/env.py")
URL = make_url(WORKER_DATABASE_URL)
# As the server's own role may be: no superuser, and the owner of its tables.
PLAIN = f"plain_{URL.database}"
LIMIT = 60


async def admin(*statements: str) -> None:
    async with engine.connect() as c:
        c = await c.execution_options(isolation_level="AUTOCOMMIT")
        for statement in statements:
            await c.execute(text(statement))


@pytest_asyncio.fixture
async def small(real_commits: None) -> AsyncIterator[AsyncEngine]:
    """A schema of its own in this worker's database, as the plain role that owns it."""
    where = f'ALTER ROLE {PLAIN} IN DATABASE "{URL.database}"'
    await admin(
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
        await admin(
            "DROP SCHEMA small CASCADE", f"DROP OWNED BY {PLAIN}", f"DROP ROLE {PLAIN}"
        )


def env_in(tmp: Path, patience: float | None, url: str) -> None:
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


def chain(
    small: AsyncEngine, tmp: Path, bodies: list[str], patience: float | None = None
) -> Config:
    """This repo's own env.py over revisions r1, r2, ... that each run one of `bodies`.
    With `patience`, for a run in a process of its own, a revision is tried so many
    seconds."""
    env_in(tmp, patience, small.url.render_as_string(hide_password=False))
    for n, body in enumerate(bodies, 1):
        down = f"'r{n - 1}'" if n > 1 else "None"
        (tmp / "versions" / f"r{n}.py").write_text(
            f"from alembic import op\nrevision = 'r{n}'\ndown_revision = {down}\n"
            f"def upgrade():\n    op.execute({body!r})\n"
        )
    return Config(str(tmp / "alembic.ini"))


async def run_alembic(tmp: Path, *typed: str) -> tuple[int, str]:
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


async def scalar(small: AsyncEngine, statement: str) -> Any:
    async with small.connect() as c:
        return await c.scalar(text(statement))


async def stands_at(small: AsyncEngine) -> str | None:
    version: str | None = await scalar(
        small, "SELECT version_num FROM small.alembic_version"
    )
    return version


async def until(found: Callable[[], Awaitable[Any]]) -> Any:
    give_up_at = time.monotonic() + LIMIT
    while not (value := await found()):
        assert time.monotonic() < give_up_at, "it never came"
        await asyncio.sleep(0.05)
    return value
