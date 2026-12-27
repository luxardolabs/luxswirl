"""Playwright's driver for one browser run, ended whole when the run ends.

Playwright's own context manager keeps no hold of a driver (a Node.js process) whose
start is cut off, and waits without a limit for one that does not end: either way the
process, and the browser under it, stays for as long as the agent runs. A driver that
gets no thread, as in a container at its process limit, hangs in its start, so there
each run leaves one.

Here the driver is asked to end, which closes its browser, has a moment for it, and is
then killed with every process under it. What it wrote goes too: each driver has a
temporary directory of its own.
"""

import asyncio
import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path
from types import TracebackType
from typing import Any

import psutil
from playwright._impl.out_of_process import PlaywrightClient
from playwright._impl.transport import PipeTransport
from playwright.async_api import Playwright

from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.checks.browser_driver")

# How long a driver asked to end may take, its browser with it. The agent gives a run
# cut off 2 s for its whole cleanup (`check_executor.CLEANUP_SECONDS`).
_END_SECONDS = 1.0
# How often a driver just asked for is looked for.
_PROCESS_LOOK_SECONDS = 0.005
_TMPDIR = "TMPDIR"
# Whether the kernel lists a thread's children. psutil finds them by reading every
# process of the machine, which among thousands holds the event loop for long.
_KERNEL_LISTS_CHILDREN = Path("/proc/thread-self/children").exists()


def _running(processes: Iterable[psutil.Process]) -> list[psutil.Process]:
    """Those of `processes` that have not ended."""
    running = []
    for each in processes:
        # swallowed-exceptions: a process that has ended is one fewer to end.
        with contextlib.suppress(psutil.Error):
            if each.is_running() and each.status() != psutil.STATUS_ZOMBIE:
                running.append(each)
    return running


def _children(process: psutil.Process) -> list[psutil.Process]:
    """The processes `process` started that still belong to it."""
    if not _KERNEL_LISTS_CHILDREN:
        searched: list[psutil.Process] = process.children()
        return searched
    pids: list[str] = []
    # blocking-io: the kernel answers from memory; there is no disk behind it.
    for thread in Path(f"/proc/{process.pid}/task").iterdir():
        # swallowed-exceptions: a thread that has ended has no children: they pass to
        # another of its process's.
        with contextlib.suppress(OSError):
            pids += (thread / "children").read_text().split()
    return [psutil.Process(int(pid)) for pid in pids]


def _with_all_under(roots: list[psutil.Process]) -> list[psutil.Process]:
    """`roots` and every process under them."""
    found = {each.pid: each for each in roots}
    waiting = list(roots)
    while waiting:
        # swallowed-exceptions: a process that has ended is one fewer to end.
        with contextlib.suppress(psutil.Error, OSError):
            for each in _children(waiting.pop()):
                if each.pid not in found:
                    found[each.pid] = each
                    waiting.append(each)
    return list(found.values())


def _kill(processes: list[psutil.Process]) -> int:
    """Kill those of `processes` that still run, and what they have started since; how
    many there were."""
    left = _running(processes)
    # Stopped first, so none starts another while the rest are found.
    for each in left:
        # swallowed-exceptions: a process that has ended is one fewer to end.
        with contextlib.suppress(psutil.Error):
            each.suspend()
    left = _running(_with_all_under(left))
    for each in left:
        # swallowed-exceptions: a process that has ended is one fewer to end.
        with contextlib.suppress(psutil.Error):
            each.kill()
    return len(left)


def _set_tmpdir(value: str | None) -> None:
    if value is None:
        os.environ.pop(_TMPDIR, None)
    else:
        os.environ[_TMPDIR] = value


def _read_error(done: asyncio.Future[Any]) -> None:
    """Read, or asyncio logs it, with its traceback, as an error nobody looked at."""
    if not done.cancelled():
        done.exception()


class BrowserDriver:
    """`async with BrowserDriver() as p:` is Playwright's `async_playwright()`, which
    leaves no process and no file behind however its block ends."""

    def __init__(self) -> None:
        self._client: PlaywrightClient | None = None
        self._directory: str | None = None

    async def __aenter__(self) -> Playwright:
        loop = asyncio.get_running_loop()
        # blocking-io: one mkdir in /tmp; a thread may be what the container lacks.
        self._directory = tempfile.mkdtemp(prefix="browser-")
        # The driver takes its environment from the agent's in the first step of the
        # task its client starts. The loop runs these three in this order with nothing
        # between, so no other driver, and nothing else, sees the directory.
        loop.call_soon(_set_tmpdir, self._directory)
        self._client = PlaywrightClient()
        loop.call_soon(_set_tmpdir, os.environ.get(_TMPDIR))
        starting = self._client._playwright
        for each in (starting, self._client._transport.on_error_future):
            each.add_done_callback(_read_error)
        try:
            return Playwright(await asyncio.shield(starting))
        except BaseException:
            # Whatever ended the start, a cut-off run's cancel among them. What ends the
            # start is the end of its process, which is there in a moment.
            try:
                while self._process() is None and not starting.done():
                    await asyncio.sleep(_PROCESS_LOOK_SECONDS)
            finally:
                if self._process() is None:
                    starting.cancel()
                await self._end()
            raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._end()

    def _process(self) -> asyncio.subprocess.Process | None:
        """The driver's process; None until it has started, and when it never did."""
        transport = None if self._client is None else self._client._transport
        return getattr(transport, "_proc", None)

    async def _end(self) -> None:
        """End the driver and all under it, within about `_END_SECONDS`. A cancel
        meanwhile takes only the waiting away."""
        try:
            process = self._process()
            if self._client is not None and process is not None:
                await self._end_process(self._client._transport, process)
        finally:
            if self._directory is not None:
                # blocking-io: a few files in /tmp, most often none; a thread may be
                # what the container lacks.
                shutil.rmtree(self._directory, ignore_errors=True)

    @staticmethod
    async def _end_process(
        transport: PipeTransport, process: asyncio.subprocess.Process
    ) -> None:
        roots: list[psutil.Process] = []
        with contextlib.suppress(psutil.Error):
            roots = _with_all_under(_running([psutil.Process(process.pid)]))
        try:
            transport.request_stop()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_END_SECONDS):
                    await process.wait()
        finally:
            if killed := _kill(roots):
                logger.warning(
                    "A browser did not end with its run: killed",
                    extra={"processes": killed},
                )
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_END_SECONDS):
                await process.wait()


def async_playwright() -> BrowserDriver:
    """Playwright, for the length of an `async with` block, and nothing after it."""
    return BrowserDriver()
