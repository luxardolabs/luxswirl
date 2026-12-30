"""An alembic command that only reads runs under any encryption key.

The key check stops a migration under a key that cannot read what is stored. It ran for
every command, so an operator with a wrong key could not even ask which revision the
database is at.
"""

from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import AsyncIterator
from typing import Any, TextIO

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import CommandLine, Config
from app.core.config import settings
from app.core.exceptions import UnreadableEncryptedValuesException
from app.crud.timescale_update_crud import TimescaleUpdateCRUD
from app.db.database import engine, one_off_session
from cryptography.fernet import Fernet
from fixtures._db_url import WORKER_DATABASE_URL
from fixtures.another_run import another_run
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


async def test_a_command_that_reads_outlives_the_update_it_waits_behind() -> None:
    """An update of TimescaleDB ends every other session, and one that waits for its turn
    has nothing yet to lose."""
    await engine.dispose()
    with another_run() as ends:
        async with one_off_session(WORKER_DATABASE_URL) as db:
            holder = await db.scalar(
                text(
                    "SELECT pid FROM pg_locks JOIN pg_database d ON d.oid = database "
                    "WHERE locktype = 'advisory' AND granted "
                    "AND d.datname = current_database()"
                )
            )
            asking = asyncio.create_task(asyncio.to_thread(_typed, "current"))
            await asyncio.sleep(3)
            assert not asking.done()
            assert await TimescaleUpdateCRUD.end_other_sessions(db, holder) >= 1
        await asyncio.to_thread(ends)
        assert "(head)" in await asking


@pytest.mark.parametrize("word", ["upgrade", "stamp"])
async def test_a_command_that_writes_is_refused(
    word: str, capfd: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as ended:
        await asyncio.to_thread(_typed, word, "head")
    assert ended.value.code == 3
    assert "is not this database's key" in capfd.readouterr().err


async def test_one_run_by_code_is_refused_as_one_that_writes() -> None:
    with pytest.raises(UnreadableEncryptedValuesException):
        await asyncio.to_thread(command.upgrade, _config(), "head")
