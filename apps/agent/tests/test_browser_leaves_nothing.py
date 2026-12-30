"""A browser run leaves no process and no file behind, however it ends.

The image's own Playwright driver and Chromium run here, as a synthetic check runs them.
Dead processes are the container's first process to clear, which is not the image's own
in the suite: `tests/install/browser.py` looks for those in the installed agent.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import gc
import logging
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psutil
import pytest
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.checks import _browser_driver
from app.checks.synthetic import SyntheticCheck

pytestmark = pytest.mark.unit

DRAWS = (
    "async def run_check(page):\n"
    "    await page.set_content('<p>drawn</p>')\n"
    "    return {'status': 'success'}\n"
)
HANGS = (
    "async def run_check(page):\n    await page.evaluate('() => { while (true) {} }')\n"
)
# A script that takes the cancel for an error of its own, as a bare `except:` does.
DEAF = (
    "import asyncio, sys\n"
    "async def run_check(page):\n"
    "    while not getattr(sys, 'deaf_may_end', False):\n"
    "        try:\n"
    "            await asyncio.sleep(0.05)\n"
    "        except:\n"
    "            pass\n"
)


@pytest.fixture(autouse=True)
def browsers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The browsers the image holds, whoever runs the suite; files in `tmp_path`."""
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH", "/home/luxswirl/.cache/ms-playwright"
    )
    monkeypatch.setattr(_browser_driver.tempfile, "tempdir", str(tmp_path))


@pytest.fixture(autouse=True)
def nothing_left() -> Iterator[None]:
    """End what a failing test left, so the next starts with none."""
    yield
    for each in _alive():
        with contextlib.suppress(psutil.Error):
            each.kill()


def _alive() -> list[psutil.Process]:
    """The live processes under this one that are a browser's or its driver's."""
    alive = []
    for each in psutil.Process().children(recursive=True):
        with contextlib.suppress(psutil.Error):
            if each.status() != psutil.STATUS_ZOMBIE and each.name().startswith(
                ("node", "chrome")
            ):
                alive.append(each)
    return alive


def _check(script: str, timeout: float) -> SyntheticCheck:
    return SyntheticCheck(
        {
            "check_id": str(uuid4()),
            "name": "browser",
            "check_type": "synthetic",
            "target": "https://site.example.test",
            "script_code": script,
            "timeout": timeout,
        }
    )


def _executor() -> CheckExecutor:
    return CheckExecutor({}, {}, {}, CheckSlots(4), asyncio.Queue(), {}, "run")


async def _run(script: str, timeout: float) -> dict:
    return await _executor().try_once(_check(script, timeout), CheckSlots(1))


def _files(directory: Path) -> list[Path]:
    return list(directory.iterdir())


async def _none_alive(within: float = 3.0) -> bool:
    """Whether every one ends in time, and the runs that wait for them with it: a run
    left behind waits in a task of its own, and a loop closed before it has seen its
    process end leaves the process's pipe open."""
    until = time.monotonic() + within
    if others := asyncio.all_tasks() - {asyncio.current_task()}:
        await asyncio.wait(others, timeout=within)
    while _alive() and time.monotonic() < until:
        await asyncio.sleep(0.05)
    return not _alive()


async def test_a_finished_run_leaves_nothing(tmp_path: Path) -> None:
    result = await _run(DRAWS, 60)

    assert result["success"], result["error"]
    assert await _none_alive(), _alive()
    assert _files(tmp_path) == []


@pytest.mark.parametrize("after", [0.0, 0.01, 0.05, 0.1, 0.2, 0.4])
async def test_a_run_cut_off_as_its_browser_starts_leaves_nothing(
    after: float, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = asyncio.create_task(_run(DRAWS, 60))
    await asyncio.sleep(after)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run

    assert await _none_alive(), _alive()
    assert _files(tmp_path) == []
    await asyncio.sleep(0.1)
    gc.collect()  # a task's unread error is logged as it is collected
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], caplog.text


async def test_a_run_cut_off_as_its_page_hangs_leaves_nothing(tmp_path: Path) -> None:
    result = await _run(HANGS, 5)

    assert result["success"] is False
    assert await _none_alive(), _alive()
    assert _files(tmp_path) == []


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "searched"])
async def test_a_driver_that_answers_nothing_is_killed_with_its_browser(
    listed: bool,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As one whose threads the container refused: it lives, and never answers. Its
    processes are found whether or not the kernel lists a thread's children."""
    assert _browser_driver._KERNEL_LISTS_CHILDREN
    monkeypatch.setattr(_browser_driver, "_KERNEL_LISTS_CHILDREN", listed)
    began = 0.0
    with caplog.at_level(logging.WARNING):
        async with _browser_driver.async_playwright() as p:
            await p.chromium.launch()
            stopped = set()
            for each in _alive():
                # A helper the browser starts with may end by itself as it is asked.
                with contextlib.suppress(psutil.NoSuchProcess):
                    name = each.name()
                    each.send_signal(signal.SIGSTOP)
                    stopped.add(name[:4])
            assert stopped == {"node", "chro"}
            began = time.monotonic()

    assert time.monotonic() - began < 3
    assert await _none_alive(), _alive()
    assert _files(tmp_path) == []
    assert "A browser did not end with its run: killed" in caplog.text


async def test_a_driver_that_cannot_be_launched_is_said_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """As the check's failure, and not in the log again as an error nobody read."""

    async def refused(*args: object, **kwargs: object) -> None:
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refused)
    result = await _run(DRAWS, 60)
    assert result["error_kind"] == "agent_no_process"
    assert _files(tmp_path) == []
    await asyncio.sleep(0.1)
    gc.collect()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], caplog.text


async def test_the_agent_keeps_its_own_temporary_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each driver is given its own, and no two that start at once share it."""
    monkeypatch.setenv("TMPDIR", "/tmp")
    drivers = [_browser_driver.async_playwright() for _ in range(3)]
    await asyncio.gather(*(each.__aenter__() for each in drivers))
    try:
        given = [each.environ()["TMPDIR"] for each in _alive()]
        assert sorted(given) == sorted(str(each._directory) for each in drivers)
        assert len(set(given)) == 3
        assert _browser_driver.os.environ["TMPDIR"] == "/tmp"
    finally:
        for each in drivers:
            await each.__aexit__(None, None, None)
    assert await _none_alive(), _alive()


async def test_a_script_that_ignores_its_end_holds_one_browser_at_most(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing can end such a script. The check says so, and starts no other browser
    beside the one it holds."""
    executor, check = _executor(), _check(DEAF, 3)
    try:
        first = await executor.try_once(check, CheckSlots(1))
        assert first["error"] == "timeout"
        held = {each.pid for each in _alive()}
        assert held

        second = await executor.try_once(check, CheckSlots(1))

        assert second["success"] is False
        assert "still goes on" in second["error"]
        assert {each.pid for each in _alive()} <= held

        # The checks are made anew each time the agent loads them.
        third = await executor.try_once(SyntheticCheck(check.config), CheckSlots(1))

        assert "still goes on" in third["error"]
        assert {each.pid for each in _alive()} <= held

        corrected = SyntheticCheck({**check.config, "script_code": DRAWS})
        assert (await executor.try_once(corrected, CheckSlots(1)))["success"]
    finally:
        monkeypatch.setattr(sys, "deaf_may_end", True, raising=False)
        assert await _none_alive(10), _alive()
