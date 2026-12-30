"""Docker kills a server ten seconds after it asks it to stop. The server, run as
its image runs it, ends before that with its shutdown steps done, whatever a client
holds open and whatever it is working on."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from datetime import timedelta
from pathlib import Path

import pytest
from app.core.datetime_utils import utc_now
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.server_process import HOST, said, server_process
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.integration

STOP_SECONDS = 10


async def _stopped(server: asyncio.subprocess.Process) -> int | None:
    """Ask the server to stop, as Docker does; its exit code, if it ended in time."""
    server.send_signal(signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(server.wait(), STOP_SECONDS)
    return server.returncode


async def test_a_half_sent_request_does_not_keep_the_server_from_stopping(
    real_commits: None, tmp_path: Path
) -> None:
    log = tmp_path / "log"
    async with server_process(log) as (server, port):
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"POST /login HTTP/1.1\r\nHost: {HOST}\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n"
            "Content-Length: 1000\r\n\r\nusername=a".encode()
        )
        await writer.drain()
        await asyncio.sleep(1)

        ended = await _stopped(server)
        writer.close()
    written = said(log)
    assert ended is not None, written[-2000:]
    assert "Async scheduler stopped" in written
    assert "Database connections closed" in written


async def test_a_running_rebuild_does_not_keep_the_server_from_stopping(
    worker_db: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """The first start after an upgrade rebuilds hours of the hourly aggregate,
    for as long as that takes."""
    async with worker_db() as db:
        agent = make_agent()
        db.add(agent)
        await db.flush()
        check = make_check(agent_id=agent.id)
        db.add(check)
        await db.flush()
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                timestamp=utc_now() - timedelta(days=5),
                success=True,
            )
        )
        await db.commit()
        table = await db.scalar(
            text(
                "SELECT format('%I.%I', materialization_hypertable_schema, "
                "materialization_hypertable_name) "
                "FROM timescaledb_information.continuous_aggregates "
                "WHERE view_name = 'check_results_hourly'"
            )
        )
    log = tmp_path / "log"
    async with worker_db() as holder:
        # Holds the rebuild for as long as the test needs it.
        await holder.execute(text(f"LOCK TABLE {table} IN EXCLUSIVE MODE"))
        async with server_process(log) as (server, _):
            async with asyncio.timeout(30), worker_db() as db:
                while not await db.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' "
                        "AND query LIKE 'CALL refresh_continuous_aggregate%' "
                        "AND datname = current_database()"
                    )
                ):
                    await db.rollback()
                    await asyncio.sleep(0.2)
            ended = await _stopped(server)
    written = said(log)
    assert ended is not None, written[-2000:]
    assert "Hourly rebuild stopped" in written
    assert "Database connections closed" in written
