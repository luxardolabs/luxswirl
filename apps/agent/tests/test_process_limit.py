"""An agent whose container is out of processes says so, before and as its checks fail.

At `pids_limit` no check can start a process or a thread. That is the agent's trouble
and not the target's, so a check says it in plain words, with a kind of its own, and
the agent's log says that the limit is near before any check fails.
"""

from __future__ import annotations

import asyncio
import errno
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import test_synthetic_error_type as browsers
from app.agent import health as health_module
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.agent.health import HealthMonitor
from app.agent.heartbeat import HeartbeatSender
from app.checks import _answer_process, _lookups, _process_limit, ping, synthetic
from app.checks._answer_query import PageQuestion
from app.checks._process_limit import Processes, processes, refusals, why_not_started
from app.checks.base import BaseCheck
from app.checks.http import HTTPCheck
from app.checks.ping import PingCheck
from app.checks.synthetic import SyntheticCheck
from app.checks.tcp import TCPCheck

pytestmark = pytest.mark.unit

AT_LIMIT = (
    "The agent could not start a process: its container is at its limit of 4096 "
    "processes (pids_limit)"
)
NO_THREAD = RuntimeError("can't start new thread")


def _eagain() -> OSError:
    return BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")


@pytest.fixture
def cgroup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A container at its limit, as the kernel's files tell it."""
    own = tmp_path / "self"
    own.write_text("0::/\n")
    monkeypatch.setattr(_process_limit, "_OWN_CGROUP", own)
    monkeypatch.setattr(_process_limit, "_CGROUPS", tmp_path)
    (tmp_path / "pids.max").write_text("4096\n")
    (tmp_path / "pids.current").write_text("4095\n")
    (tmp_path / "pids.events").write_text("max 7\n")
    return tmp_path


def _config(check_type: str, target: str, **more: Any) -> dict[str, Any]:
    return {
        "check_id": str(uuid4()),
        "name": "c",
        "check_type": check_type,
        "target": target,
        **more,
    }


async def _run(check: BaseCheck) -> dict[str, Any]:
    slots = CheckSlots(1)
    executor = CheckExecutor({}, {}, {}, slots, asyncio.Queue(), {}, "run")
    return await executor.try_once(check, slots)


def test_the_kernels_figures_are_read(cgroup: Path) -> None:
    assert processes() == Processes(4095, 4096)
    assert refusals() == 7


def test_a_service_of_its_own_group_reads_that_groups(cgroup: Path) -> None:
    (cgroup / "self").write_text("1:name=systemd:/x\n0::/system.slice/a.service\n")
    group = cgroup / "system.slice" / "a.service"
    group.mkdir(parents=True)
    (group / "pids.max").write_text("50\n")
    (group / "pids.current").write_text("5\n")
    assert processes() == Processes(5, 50)
    assert refusals() == 0


def test_no_limit_and_no_figures_are_none(cgroup: Path) -> None:
    (cgroup / "pids.max").write_text("max\n")
    assert processes() is None
    (cgroup / "self").unlink()
    assert processes() is None
    assert refusals() == 0


def test_only_a_refused_process_is_one(cgroup: Path) -> None:
    assert why_not_started(ConnectionRefusedError(errno.ECONNREFUSED, "x")) is None
    assert why_not_started(RuntimeError("other")) is None
    assert why_not_started(None, 7) is None
    assert why_not_started(None, 6) == AT_LIMIT
    behind = ValueError("x")
    behind.__cause__ = _eagain()
    assert why_not_started(behind) == AT_LIMIT
    (cgroup / "pids.current").write_text("12\n")
    assert why_not_started(_eagain()) == (
        "The agent could not start a process: the system refused it one"
    )


async def test_a_ping_without_a_process_says_so(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise _eagain()

    monkeypatch.setattr(ping, "run_subprocess_safely", refused)
    result = await _run(PingCheck(_config("ping", "127.0.0.1")))
    assert result["error"] == AT_LIMIT
    assert (result["error_kind"], result["error_type"]) == (
        "agent_no_process",
        "unknown_error",
    )


async def test_a_reader_without_a_process_says_so(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused() -> Any:
        raise _eagain()

    monkeypatch.setattr(_answer_process, "_start", refused)
    question = PageQuestion(assertions=(), charset=None, seconds=5)
    verdict = await _answer_process.AnswerProcesses().verdict(b"", question, "h")
    assert (verdict.error, verdict.failure) == (AT_LIMIT, "agent_no_process")


@pytest.mark.parametrize(
    "check",
    [
        lambda: HTTPCheck(_config("http", "http://site.example.test/")),
        lambda: TCPCheck(_config("tcp", "site.example.test", port=80)),
        lambda: PingCheck(_config("ping", "site.example.test")),
    ],
    ids=["http", "tcp", "ping"],
)
async def test_a_lookup_without_a_thread_says_so(
    check: Any, cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Full(ThreadPoolExecutor):
        def submit(self, *args: Any, **kwargs: Any) -> Any:
            raise NO_THREAD

    monkeypatch.setattr(_lookups, "TARGET_LOOKUPS", Full())
    result = await _run(check())
    assert result["error"] == AT_LIMIT
    assert result["error_kind"] == "agent_no_process"


class _Playwright:
    """`async_playwright()` that ends as the test says, a refusal counted or not."""

    ends: Any = None

    async def __aenter__(self) -> Any:
        await type(self).ends()

    async def __aexit__(self, *exc: object) -> None:
        return None


async def _browser(
    monkeypatch: pytest.MonkeyPatch, cgroup: Path, ends: Any, *, refused: bool
) -> dict[str, Any]:
    async def start() -> None:
        if refused:
            (cgroup / "pids.events").write_text("max 9\n")
        await ends()

    monkeypatch.setattr(_Playwright, "ends", staticmethod(start))
    monkeypatch.setattr(synthetic, "async_playwright", _Playwright)
    config = _config("synthetic", "https://x.test", script_code="pass", timeout=0.3)
    return await _run(SyntheticCheck(config))


async def _closed() -> None:
    raise RuntimeError("Connection closed while reading from the driver")


async def test_a_browser_without_a_process_says_so(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Playwright's own words name no process: `Connection closed while reading`."""
    result = await _browser(monkeypatch, cgroup, _closed, refused=True)
    assert result["error"] == f"Playwright initialization failed: {AT_LIMIT}"
    assert result["error_kind"] == "agent_no_process"
    assert "Traceback" not in str(result)


async def test_a_browser_that_hangs_without_a_process_says_so(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hangs() -> None:
        await asyncio.sleep(30)

    result = await _browser(monkeypatch, cgroup, hangs, refused=True)
    assert result["error"] == f"Playwright initialization failed: {AT_LIMIT}"
    assert result["error_kind"] == "agent_no_process"
    result = await _browser(monkeypatch, cgroup, hangs, refused=False)
    assert (result["error"], result["error_kind"]) == ("timeout", "timeout_error")


async def test_a_browser_that_fails_otherwise_keeps_its_own_words(
    cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = await _browser(monkeypatch, cgroup, _closed, refused=False)
    assert "Connection closed while reading from the driver" in result["error"]
    assert "error_kind" not in result


@pytest.mark.parametrize(
    ("said", "agents"),
    [
        ("Your account has been closed", False),
        ("Page.goto: Page crashed", True),
        ("Page.title: Target page, context or browser has been closed", True),
    ],
)
async def test_only_a_browser_that_lost_a_process_is_the_agents_trouble(
    said: str, agents: bool, cgroup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process refused meanwhile, to this run or another, is not what failed a script
    that failed for reasons of its own; and its own error is kept either way."""
    script = (
        "from pathlib import Path\n"
        "class Error(Exception): pass\n"
        "async def run_check(page):\n"
        f"    Path({str(cgroup / 'pids.events')!r}).write_text('max 9')\n"
        f"    raise Error({said!r})\n"
    )
    result = await browsers._run(monkeypatch, script)
    assert said in result["error"]
    assert result["error"].startswith("Playwright init") is agents
    assert (result.get("error_kind") == "agent_no_process") is agents


def _said(caplog: pytest.LogCaptureFixture) -> list[Any]:
    return [r for r in caplog.records if "nears its process limit" in r.message]


async def test_the_agent_warns_once_as_the_limit_nears(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    held = 100
    monkeypatch.setattr(health_module, "processes", lambda: Processes(held, 1000))
    monitor = HealthMonitor(
        config={},
        metrics={"heartbeats": 0},
        reporter=None,  # type: ignore[arg-type]  # the watchdog flushes no queue here
        result_queue=asyncio.Queue(),
        checks=[],
        watchdog_interval=0.01,  # type: ignore[arg-type]  # seconds, a test's few
    )
    monitor.start()
    loop = asyncio.create_task(monitor.monitor_result_processing())
    with caplog.at_level(logging.WARNING):
        await asyncio.sleep(0.1)
        assert _said(caplog) == []
        held = 800
        await asyncio.sleep(0.1)
        held = 790  # hovers at the line: said already
        await asyncio.sleep(0.05)
        held = 900
        await asyncio.sleep(0.1)
        assert len(_said(caplog)) == 1
        assert (_said(caplog)[0].processes, _said(caplog)[0].process_limit) == (
            800,
            1000,
        )
        held = 100
        await asyncio.sleep(0.05)
        held = 950
        await asyncio.sleep(0.1)
        assert len(_said(caplog)) == 2
    monitor.stop()
    await loop


class _Child:
    def __init__(self, name: str, status: str) -> None:
        self.name = lambda: name
        self.status = lambda: status


def test_children_that_stay_are_said_once_a_climb_by_what_they_are(
    caplog: pytest.LogCaptureFixture,
) -> None:
    monitor = HealthMonitor({}, {}, None, asyncio.Queue(), [])  # type: ignore[arg-type]  # no reporter is asked
    many: list[Any] = [_Child("chrome-headless", "zombie")] * 60
    many += [_Child("node-MainThread", "sleeping")] * 3

    def look(children: list[Any], times: int) -> int:
        for _ in range(times):
            monitor._watch_children(children)
        return len([r for r in caplog.records if "Many child processes" in r.message])

    with caplog.at_level(logging.WARNING):
        assert look(many, 2) == 0  # the browsers of a moment
        assert look([], 1) == 0
        assert look(many, 20) == 1
        assert look([], 1) == 1
        assert look(many, 20) == 1  # the same climb, but for a moment
        assert look([], 3) == 1
        assert look(many, 5) == 2
    assert caplog.records[0].subprocesses == (
        "60 dead chrome-headless, 3 live node-MainThread"
    )


def test_a_heartbeat_says_what_the_container_holds(cgroup: Path) -> None:
    assert HeartbeatSender._container_processes() == {
        "container_processes": 4095,
        "container_process_limit": 4096,
    }
    (cgroup / "pids.max").write_text("max")
    assert HeartbeatSender._container_processes() == {}


def test_an_agent_with_no_limit_says_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(health_module, "processes", lambda: None)
    monitor = HealthMonitor({}, {}, None, asyncio.Queue(), [])  # type: ignore[arg-type]  # no reporter is asked
    monitor._watch_process_limit()
    assert not caplog.records
