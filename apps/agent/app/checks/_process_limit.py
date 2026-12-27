"""How many processes, and how much memory, the agent's container holds of those it may,
and what a check says that could not start a process.

A container's limit (`pids_limit`) counts threads and dead processes nobody cleared too.
At it, no check that needs a process or a thread can run, whatever its target does.
"""

import errno
from pathlib import Path
from typing import NamedTuple

# Where a control group's files are, and which group this process is in: `/` in a
# container, a service's own on a machine that runs the agent without one.
_CGROUPS = Path("/sys/fs/cgroup")
_OWN_CGROUP = Path("/proc/self/cgroup")
# The share of the limit from which a refused process is taken for the limit's doing.
_NEAR = 0.9


class NoProcessError(Exception):
    """The agent could not start a process or a thread a check needs; it says why."""


class Processes(NamedTuple):
    """The processes and threads a container holds, and the most it may."""

    held: int
    limit: int


def _read(name: str) -> str | None:
    """The control group's file `name`; None where there is none."""
    try:
        # blocking-io: the kernel answers from memory; there is no disk behind it.
        for line in _OWN_CGROUP.read_text().splitlines():
            if line.startswith("0::"):
                return (_CGROUPS / line[3:].lstrip("/") / name).read_text()
    # swallowed-exceptions: a machine that does not count processes this way has no
    # figure to give, and the checks run without one.
    except OSError:
        return None
    return None


def processes() -> Processes | None:
    """What the container holds of its limit; None when it has no limit."""
    held, limit = _read("pids.current"), _read("pids.max")
    try:
        return Processes(int(held or ""), int(limit or ""))
    except ValueError:  # `max`: no limit
        return None


class Memory(NamedTuple):
    """The bytes of memory a container holds, and the most it may."""

    held: int
    limit: int


def memory() -> Memory | None:
    """What the container holds of its memory limit; None when it has no limit. The
    files the kernel keeps in memory only while nothing needs the room are left out:
    they are given back before the limit is met."""
    held, limit = _read("memory.current"), _read("memory.max")
    kept = 0
    for line in (_read("memory.stat") or "").splitlines():
        name, _, value = line.partition(" ")
        if name == "inactive_file" and value.isdigit():
            kept = int(value)
    try:
        return Memory(max(int(held or "") - kept, 0), int(limit or ""))
    except ValueError:  # `max`: no limit
        return None


def refusals() -> int:
    """How often the container was refused a process for its limit since it started."""
    for line in (_read("pids.events") or "").splitlines():
        name, _, count = line.partition(" ")
        if name == "max" and count.isdigit():
            return int(count)
    return 0


def _refused_one(error: BaseException | None) -> bool:
    """Whether `error`, or what it came of, is a process or a thread the system
    refused to start."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, OSError) and error.errno == errno.EAGAIN:
            return True
        if isinstance(error, RuntimeError) and "can't start new thread" in str(error):
            return True
        error = error.__cause__ or error.__context__
    return False


def why_not_started(
    error: BaseException | None, refused_before: int | None = None
) -> str | None:
    """That the agent could not start a process, and why, in plain words: when that is
    what `error` says, or when the container was refused one since it had been
    `refused_before` times. None when it is something else."""
    counted = refused_before is not None and refusals() > refused_before
    if not counted and not _refused_one(error):
        return None
    now = processes()
    if now and (counted or now.held >= now.limit * _NEAR):
        return (
            "The agent could not start a process: its container is at its limit of "
            f"{now.limit} processes (pids_limit)"
        )
    return "The agent could not start a process: the system refused it one"
