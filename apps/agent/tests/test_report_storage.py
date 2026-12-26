"""The local store of unsent results never stops the agent's reports, and a stop sends
what the agent still holds."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.agent.reporter import Reporter
from app.agent.result_processor import ResultProcessor

pytestmark = pytest.mark.unit


class _Server:
    def __init__(self) -> None:
        self.status = 200
        self.waits = 0.0
        self.taken: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(self.waits)
        if self.status == 200:
            checks = json.loads(request.content)["checks"]
            self.taken.extend(each["display_name"] for each in checks)
        return httpx.Response(self.status, json={"data": {}})


def _reporter(path: Path, server: _Server, **config: Any) -> Reporter:
    reporter = Reporter(
        {
            "server_url": "http://server.test",
            "agent_id": str(uuid4()),
            "report_storage_path": str(path),
            "report_interval": 0.2,
            "report_process_interval": 1,
            "report_retry_delay": 0.05,
            "report_max_retries": 1,
            **config,
        }
    )
    reporter.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return reporter


@asynccontextmanager
async def _reporting(
    path: Path, server: _Server
) -> AsyncIterator[Callable[[str], Any]]:
    """An agent's result processor at work; yields how a result is handed to it."""
    reporter = _reporter(path, server)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    processor = ResultProcessor({}, reporter, queue, result_queue_timeout=0.05)
    processor.start()
    task = asyncio.create_task(processor.process_results())

    async def give(name: str) -> None:
        await queue.put({"success": True, "display_name": name})
        await asyncio.sleep(1.2)

    try:
        yield give
        assert not task.done(), "the result processor ended"
    finally:
        processor.stop()
        await reporter.stop()
        await asyncio.wait({task}, timeout=5)


def _aside(path: Path) -> list[Path]:
    return [
        each
        for each in path.glob("pending_reports.db.damaged-*")
        if not each.name.endswith(("-wal", "-shm"))
    ]


async def test_a_store_damaged_at_start_is_moved_aside_and_results_are_sent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    damaged = b"\0" * 8192
    (tmp_path / "pending_reports.db").write_bytes(damaged)
    server = _Server()
    async with _reporting(tmp_path, server) as give:
        await give("a")
        assert server.taken == ["a"]
        server.status = 503
        await give("b")
        server.status = 200
        await asyncio.sleep(2.5)
        assert server.taken == ["a", "b"]  # stored in the new one, and replayed
    assert [each.read_bytes() for each in _aside(tmp_path)] == [damaged]
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert [r.getMessage()[:42] for r in errors] == [
        "The local store of unsent results is damag"
    ]


async def test_a_store_damaged_while_the_agent_runs_ends_nothing(
    tmp_path: Path,
) -> None:
    server = _Server()
    async with _reporting(tmp_path, server) as give:
        await give("a")
        db = tmp_path / "pending_reports.db"
        db.with_name(db.name + "-wal").unlink(missing_ok=True)
        db.write_bytes(b"not a database, but long enough to be read as one" * 100)
        server.status = 503
        await give("b")
        server.status = 200
        await asyncio.sleep(2.5)
        await give("c")
        assert sorted(server.taken) == ["a", "b", "c"]
    assert len(_aside(tmp_path)) == 1


async def test_with_no_store_at_all_the_agent_reports_and_says_so_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "pending_reports.db"
    blocked.mkdir()  # nothing SQLite can open
    server = _Server()
    async with _reporting(tmp_path, server) as give:
        await give("a")
        await give("b")
        assert server.taken == ["a", "b"]
        assert (
            len([r for r in caplog.records if "cannot be used" in r.getMessage()]) == 1
        )
        blocked.rmdir()  # it works again: used again, with no restart
        server.status = 503
        await give("c")
    with closing(sqlite3.connect(blocked)) as db:
        assert db.execute("SELECT COUNT(*) FROM pending_batches").fetchone() == (1,)


async def test_a_reports_path_that_cannot_be_made_does_not_stop_the_reporter(
    tmp_path: Path,
) -> None:
    (tmp_path / "file").write_text("in the way")
    server = _Server()
    async with _reporting(tmp_path / "file" / "reports", server) as give:
        await give("a")
        assert server.taken == ["a"]


@pytest.mark.parametrize("answers", ["at once", "never", "503"])
async def test_a_stop_sends_what_it_holds_or_stores_it_in_time(
    tmp_path: Path, answers: str
) -> None:
    server = _Server()
    if answers == "never":
        server.waits = 60
    if answers == "503":
        server.status = 503
    reporter = _reporter(tmp_path, server, report_interval=60, report_max_retries=3)
    await reporter.start()
    await reporter.add_result({"success": False, "display_name": "last"})
    began = time.monotonic()
    await reporter.stop()
    took = time.monotonic() - began
    with closing(sqlite3.connect(tmp_path / "pending_reports.db")) as db:
        (stored,) = db.execute("SELECT COUNT(*) FROM pending_batches").fetchone()
    sent = answers == "at once"
    assert (len(server.taken), stored) == ((1, 0) if sent else (0, 1))
    assert took < 3.5


async def test_a_stop_out_of_time_only_stores(tmp_path: Path) -> None:
    server = _Server()
    server.waits = 60
    reporter = _reporter(tmp_path, server, report_interval=60)
    await reporter.start()
    await reporter.add_result({"success": False, "display_name": "last"})
    reporter.stop_by = time.monotonic() - 1
    began = time.monotonic()
    await reporter.stop()
    assert time.monotonic() - began < 1
    with closing(sqlite3.connect(tmp_path / "pending_reports.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM pending_batches").fetchone() == (1,)


@pytest.mark.parametrize("retrying", [False, True], ids=["idle", "between-tries"])
async def test_a_stop_ends_the_replays_wait(tmp_path: Path, retrying: bool) -> None:
    """The stop has seconds in all: none of them go on a wait of the replay's."""
    server = _Server()
    if retrying:
        server.status = 503
        earlier = _reporter(tmp_path, server, report_interval=60)
        await earlier.start()
        await earlier.add_result({"success": True, "display_name": "stored"})
        await earlier.stop()
    reporter = _reporter(
        tmp_path,
        server,
        report_interval=60,
        report_process_interval=30,
        report_retry_delay=30,
    )
    await reporter.start()
    await asyncio.sleep(0.3)
    began = time.monotonic()
    await reporter.stop()
    assert time.monotonic() - began < 0.6
