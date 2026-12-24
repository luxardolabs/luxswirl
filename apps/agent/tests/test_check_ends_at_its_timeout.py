"""A check ends at its timeout, or when the server holds its agent out, whatever its
target does: a database that goes silent part way through its answer, a target that
reads nothing, a run that ignores its cancel."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
import test_database_answer_limit as databases
import test_synthetic_error_type as browsers
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks.base import BaseCheck
from app.checks.tcp import TCPCheck

pytestmark = pytest.mark.unit

# What a check may take past its timeout.
GRACE = 2.0


@asynccontextmanager
async def _stalling(kind: str, rows: int) -> AsyncIterator[tuple[int, list[int]]]:
    """A database that sends about `rows` rows of its answer, then nothing more; and
    the connections it was opened."""
    opened: list[int] = []
    tasks: list[asyncio.Task[None]] = []
    writers: list[asyncio.StreamWriter] = []
    async with databases.KINDS[kind][0](10, 5000) as real:

        async def relay(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            opened.append(1)
            up_r, up_w = await asyncio.open_connection("127.0.0.1", real)
            writers.extend([w, up_w])

            async def upward() -> None:
                with contextlib.suppress(ConnectionError):
                    while data := await r.read(65536):
                        up_w.write(data)

            tasks.append(asyncio.create_task(upward()))
            left = 400 + rows * 15
            with contextlib.suppress(ConnectionError):
                while left > 0 and (data := await up_r.read(min(left, 4096))):
                    w.write(data)
                    await w.drain()
                    left -= len(data)
                await asyncio.sleep(60)

        server = await asyncio.start_server(relay, "127.0.0.1", 0)
        try:
            yield server.sockets[0].getsockname()[1], opened
        finally:
            server.close()
            for task in tasks:
                task.cancel()
            for writer in writers:
                writer.transport.abort()


def _config(check_type: str, target: str, **config: Any) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": "c",
        "check_type": check_type,
        "target": target,
        "timeout": 1,
        "interval": 60,
        **config,
    }


def _database_check(kind: str, port: int, **config: Any) -> BaseCheck:
    return databases.KINDS[kind][1](
        _config(kind, f"{kind}://u:p@127.0.0.1:{port}/d", **config)
    )


def _executor() -> CheckExecutor:
    return CheckExecutor(
        config={},
        metrics={
            "checks_executed": 0,
            "checks_succeeded": 0,
            "checks_failed": 0,
            "result_queue_max_size": 0,
        },
        check_stats={
            "c": {"total_runs": 0, "successes": 0, "failures": 0, "total_latency": 0}
        },
        semaphore=CheckSlots(1),
        result_queue=asyncio.Queue(),
        last_state={},
        run_id="r",
    )


async def _timed_out(executor: CheckExecutor, check: BaseCheck) -> None:
    """The run ends as a timed-out check soon after its 1 s, its slot given back."""
    run = asyncio.create_task(executor.run_check(check))
    done, _ = await asyncio.wait({run}, timeout=1 + GRACE + 1.5)
    if not done:
        run.cancel()
    assert done, "the check outlived its timeout"
    result = executor.result_queue.get_nowait()
    assert (result["error"], result["error_kind"]) == ("timeout", "timeout_error")
    assert not executor.semaphore.locked()


@pytest.mark.parametrize("kind", ["mysql", "postgres"])
async def test_a_database_silent_part_way_is_a_timed_out_check(kind: str) -> None:
    async with _stalling(kind, 100) as (port, _):
        await _timed_out(_executor(), _database_check(kind, port))


@pytest.mark.parametrize("kind", ["mysql", "postgres"])
async def test_a_database_check_alone_ends_soon_after_its_cancel(kind: str) -> None:
    """The check itself, with nothing around it to cut its cleanup off."""
    async with _stalling(kind, 100) as (port, _):
        run = asyncio.create_task(_database_check(kind, port, timeout=20).run())
        await asyncio.sleep(0.7)
        run.cancel()
        done, _ = await asyncio.wait({run}, timeout=GRACE)
        run.cancel()
        assert done and run.cancelled()


@pytest.mark.parametrize("kind", ["mysql", "postgres"])
async def test_a_check_cut_off_while_rows_arrive_is_not_tried_again(kind: str) -> None:
    """A hold cancels every check in flight."""
    executor = _executor()
    async with _stalling(kind, 100) as (port, opened):
        check = _database_check(
            kind, port, timeout=20, retry_attempts=2, retry_interval=0.1
        )
        run = asyncio.create_task(executor.run_check(check))
        await asyncio.sleep(0.7)
        assert len(opened) == 1
        run.cancel()
        done, _ = await asyncio.wait({run}, timeout=GRACE + 1)
        await asyncio.sleep(0.5)
        # PostgreSQL's cancel of the query is a connection of its own.
        assert len(opened) <= (2 if kind == "postgres" else 1)
    assert done and run.cancelled()
    assert executor.result_queue.empty()


async def test_a_mysql_check_cut_off_between_two_rows_ends_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check gives the other tasks a turn between rows it already has."""
    sleep = asyncio.sleep
    turns = 0
    run: asyncio.Task[Any] | None = None

    async def cancelled_there(seconds: float) -> None:
        nonlocal turns
        if seconds == 0 and run is not None and asyncio.current_task() is run:
            turns += 1
            run.cancel()
        await sleep(seconds)

    async with _stalling("mysql", 2000) as (port, _):
        check = _database_check("mysql", port, timeout=20)
        monkeypatch.setattr(asyncio, "sleep", cancelled_there)
        run = asyncio.create_task(check.run())
        done, _ = await asyncio.wait({run}, timeout=3)
        run.cancel()
        assert done and run.cancelled()
    assert turns == 1


async def test_a_tcp_check_of_a_target_that_reads_nothing_ends() -> None:
    held: list[asyncio.StreamWriter] = []

    async def deaf(_: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        held.append(w)
        await asyncio.sleep(60)

    server = await asyncio.start_server(deaf, "127.0.0.1", 0, limit=1024)
    port = server.sockets[0].getsockname()[1]
    config = _config("tcp", "127.0.0.1", port=port, send_string="x" * (32 << 20))
    run = asyncio.create_task(TCPCheck(config).run())
    try:
        await asyncio.sleep(0.5)
        run.cancel()
        done, _ = await asyncio.wait({run}, timeout=GRACE)
        run.cancel()
        assert done, "the check waits on a target that reads nothing"
    finally:
        for writer in held:
            writer.transport.abort()
        server.close()


class _Deaf(BaseCheck):
    """A run that takes no notice of being cancelled."""

    ended = False

    async def run(self) -> dict[str, Any]:
        while not _Deaf.ended:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.05)
        return self.create_result(success=True)


@pytest.fixture
def deaf() -> Iterator[type[_Deaf]]:
    _Deaf.ended = False
    yield _Deaf
    _Deaf.ended = True


async def test_a_run_that_ignores_its_cancel_frees_its_slot(
    deaf: type[_Deaf],
) -> None:
    executor = _executor()
    began = time.monotonic()
    try:
        await _timed_out(executor, deaf(_config("ping", "h")))
        assert time.monotonic() - began >= 1 + GRACE
    finally:
        deaf.ended = True
        await asyncio.sleep(0.2)
    assert executor.result_queue.empty()  # what it says later is nobody's result


async def test_a_browser_run_cut_off_closes_its_browser_and_captures_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody reads what a cut-off run captured, and a page that hangs would hold
    each capture for Playwright's own 30 s."""
    did: list[str] = []

    async def hangs(self: Any, **_: Any) -> bytes:
        did.append("screenshot")
        await asyncio.sleep(30)
        return b""

    async def close(self: Any) -> None:
        did.append("closed")

    monkeypatch.setattr(browsers._Page, "screenshot", hangs)
    monkeypatch.setattr(browsers._Browser, "close", close)
    script = "import asyncio\nasync def run_check(page):\n    await asyncio.sleep(30)\n"
    run = asyncio.create_task(browsers._run(monkeypatch, script))
    await asyncio.sleep(0.3)
    run.cancel()
    done, _ = await asyncio.wait({run}, timeout=1)
    run.cancel()
    assert done and run.cancelled()
    assert did == ["closed"]
