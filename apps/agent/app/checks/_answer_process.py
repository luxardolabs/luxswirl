"""Where a question of an answer that could take long is answered: a process that can be
killed.

A thread cannot be stopped, so a query that outlasts its check's timeout would keep its
thread for as long as it runs, and with it every later check and the agent's own stop.
Each question here (`_answer_query.Question`) is given to a process of its own, one of a
few, which is killed and reaped the moment its check stops waiting: at its timeout, when
the check is cancelled, or as the agent stops. One that answered in time is kept for the
next question, since starting one costs more than most questions do.

A process is given the answer and the question on its standard input and nothing else:
no environment, so none of the agent's secrets, and no file. It may hold at most
`MAX_MEMORY_BYTES`.
"""

import asyncio
import contextlib
import sys
import weakref
from asyncio.subprocess import DEVNULL, PIPE, Process
from pathlib import Path

from app.checks import _answer_query
from app.checks._answer_query import Question, Verdict
from app.checks._process_limit import why_not_started
from app.shared.logger import get_logger

# The most processes at once. A check past it waits, within its own timeout.
MAX_PROCESSES = 4
# The most of them for the checks of one target host, so a target whose answers are
# slow to read never holds up the checks of every other.
MAX_PER_HOST = 2
# The most memory of one: what the largest answer a check reads takes, parsed.
MAX_MEMORY_BYTES = 1 << 30
# How long past a question's own time its process is waited for: a query that ends
# itself says so.
_GRACE_SECONDS = 0.5
_WRITE_BYTES = 256 * 1024
_MAX_LINE_BYTES = 1 << 20

# What a process runs. The agent's own directory goes last on the path, so nothing in
# it stands in for a module of Python's.
_PROGRAM = (
    "import sys; sys.path.append(sys.argv[1]); "
    "from app.checks._answer_query import main; main()"
)
_AGENT_DIRECTORY = str(Path(_answer_query.__file__).parents[2])

logger = get_logger("luxswirl.agent.checks.answer")


async def _end(process: Process) -> None:
    """Kill `process`, if it still runs, and reap it."""
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    await process.wait()


async def _start() -> Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _PROGRAM,
        _AGENT_DIRECTORY,
        stdin=PIPE,
        stdout=PIPE,
        stderr=DEVNULL,
        env={},
        cwd="/",
        limit=_MAX_LINE_BYTES,
        # Ctrl-C reaches the agent's whole process group: the agent, still draining,
        # ends this one itself.
        start_new_session=True,
    )


async def _exchange(process: Process, content: bytes, question: Question) -> bytes:
    """The line `process` answers `question` with; empty when it ended first."""
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("The process has no pipes")
    try:
        process.stdin.write(
            _answer_query.encoded_question(question, len(content), MAX_MEMORY_BYTES)
        )
        whole = memoryview(content)
        for at in range(0, len(content), _WRITE_BYTES):
            process.stdin.write(whole[at : at + _WRITE_BYTES])
            await process.stdin.drain()
        return await process.stdout.readline()
    # swallowed-exceptions: the process ended while it was written to; the caller
    # reports it as the check's failure.
    except ConnectionError:
        return b""


class AnswerProcesses:
    """The processes, at most `most` at once, for one event loop."""

    def __init__(self, most: int = MAX_PROCESSES) -> None:
        self._slots = asyncio.Semaphore(most)
        # Each host's own slots, kept while a check of it holds or awaits one.
        self._host_slots: weakref.WeakValueDictionary[str, asyncio.Semaphore] = (
            weakref.WeakValueDictionary()
        )
        self._idle: list[Process] = []
        self._closed = False

    async def verdict(self, content: bytes, question: Question, host: str) -> Verdict:
        """The verdict on `question` of an answer the check of target `host` got,
        at most `MAX_PER_HOST` at once for one host. A process that ends before it answers (killed
        for its memory, or crashed) is the check's failure, by name.

        Raises:
            TimeoutError: There is none within the question's time.
        """
        host_slots = self._host_slots.setdefault(host, asyncio.Semaphore(MAX_PER_HOST))
        async with asyncio.timeout(max(0.0, question.seconds) + _GRACE_SECONDS):
            async with host_slots, self._slots:
                return await self._answered(content, question)

    async def _answered(self, content: bytes, question: Question) -> Verdict:
        """`verdict`, in a slot the caller holds."""
        try:
            process = await self._taken()
        except OSError as e:
            if why := why_not_started(e):
                return Verdict(False, why, "agent_no_process")
            return Verdict(
                False,
                f"The response could not be read: no process started ({e.strerror})",
                "unknown_error",
            )
        keep = False
        try:
            line = await _exchange(process, content, question)
            if line.endswith(b"\n"):
                verdict, fit = _answer_query.decoded_verdict(line)
                keep = fit and not self._closed
                return verdict
        finally:
            if keep:
                self._idle.append(process)
            else:
                await _end(process)
        logger.warning(
            "The process reading a response ended before it answered",
            extra={"exit_code": process.returncode, "response_size": len(content)},
        )
        return Verdict(
            False,
            "The response could not be read: the process reading it ended "
            f"(exit code {process.returncode})",
            "invalid_response",
        )

    async def _taken(self) -> Process:
        """A process with no question: one kept, else a new one."""
        while self._idle:
            process = self._idle.pop()
            if process.returncode is None:
                return process
        return await _start()

    async def aclose(self) -> None:
        """End the processes kept for a next question, and keep none from here on."""
        self._closed = True
        while self._idle:
            await _end(self._idle.pop())


_by_loop: dict[asyncio.AbstractEventLoop, AnswerProcesses] = {}


def _of_this_loop() -> AnswerProcesses:
    """The running event loop's processes: an agent has one loop, its tests many."""
    loop = asyncio.get_running_loop()
    found = _by_loop.get(loop)
    if found is None:
        for closed in [each for each in _by_loop if each.is_closed()]:
            del _by_loop[closed]
        found = _by_loop[loop] = AnswerProcesses()
    return found


async def answer(content: bytes, question: Question, *, host: str) -> Verdict:
    """The verdict on `question` of `content`, the answer of a check's target `host`:
    at once for a small, bounded question, else from a process, so no other task of
    the agent waits on it.

    Raises:
        TimeoutError: There is none within the question's time, whether the query
            stopped itself or its process was ended.
    """
    verdict = _answer_query.quick_verdict(content, question)
    if verdict is None:
        verdict = await _of_this_loop().verdict(content, question, host)
    if verdict.failure == "timeout_error":
        raise TimeoutError(verdict.error)
    return verdict


async def aclose_all() -> None:
    """End every kept process. Safe to call when none was ever started."""
    processes = _by_loop.get(asyncio.get_running_loop())
    if processes is not None:
        await processes.aclose()
