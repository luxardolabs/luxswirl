"""An alembic command that only reads runs under any encryption key.

The key check stops a migration under a key that cannot read what is stored. It ran for
every command, so an operator with a wrong key could not even ask which revision the
database is at.
"""

from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import AsyncIterator, Callable
from typing import Any, TextIO

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import CommandLine, Config
from app.core.config import settings
from app.core.exceptions import UnreadableEncryptedValuesException
from app.db.database import engine
from cryptography.fernet import Fernet
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.factories import make_agent, make_check
from sqlalchemy import text

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture(autouse=True)
async def another_key(
    worker_db: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """A check stored under one key, and the server configured with another."""
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        s.add(make_check(agent_id=agent.id, target="https://u:p@example.com/"))
        await s.commit()
    monkeypatch.setattr(
        settings.security, "field_encryption_key", Fernet.generate_key().decode()
    )
    yield


def _config(options: Any = None, said: TextIO = sys.stdout) -> Config:
    config = Config("alembic.ini", cmd_opts=options, stdout=said)
    config.set_main_option("sqlalchemy.url", WORKER_DATABASE_URL)
    return config


def _typed(*words: str) -> str:
    """What the command says, typed as an operator types it."""
    line = CommandLine()
    options = line.parser.parse_args(words)
    said = io.StringIO()
    line.run_cmd(_config(options, said), options)
    return said.getvalue()


@pytest.mark.parametrize(
    "words",
    [("current",), ("history", "--indicate-current"), ("heads",)],
    ids=lambda words: words[0],
)
async def test_a_command_that_reads_answers(words: tuple[str, ...]) -> None:
    assert "(head)" in await asyncio.to_thread(_typed, *words)


async def test_a_command_that_reads_waits_for_no_migration() -> None:
    """A run that migrates holds this lock to its end."""
    async with engine.connect() as migrating:
        await migrating.execute(text("SELECT pg_advisory_lock(1826301600, 0)"))
        asking = asyncio.create_task(asyncio.to_thread(_typed, "current"))
        done, _ = await asyncio.wait({asking}, timeout=15)
        await migrating.execute(text("SELECT pg_advisory_unlock_all()"))
        said = await asking
    assert done, "it waited"
    assert "(head)" in said


@pytest.mark.parametrize(
    "run",
    [
        lambda: _typed("upgrade", "head"),
        lambda: _typed("stamp", "head"),
        # Run by code, which names no command: checked as one that writes.
        lambda: command.upgrade(_config(), "head"),
    ],
    ids=["upgrade", "stamp", "by-code"],
)
async def test_a_command_that_writes_is_refused(run: Callable[[], object]) -> None:
    with pytest.raises(UnreadableEncryptedValuesException):
        await asyncio.to_thread(run)
