"""When each check runs next.

Checks that become due at the same instant (every one of them at a start) would
start together, and each would then measure how long the others kept the event
loop: tens to hundreds of milliseconds on a target that answers in one. So
checks scheduled together start one after another, evenly over a short window:
`START_WINDOW` seconds, or `WINDOW_SHARE` of the check's own interval when that
is less. From its first run a check keeps its phase: it is due every interval
after it, whatever the others do, so checks once apart stay apart.

A reload changes only what it changed: a check still in the list keeps its phase,
one whose interval changed runs an interval after its last run, and a new one is
scheduled as at a start.
"""

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.checks.base import BaseCheck
from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.schedule")

# The most seconds a check waits for its first run.
START_WINDOW = 5.0
# The most of its own interval a check waits for its first run.
WINDOW_SHARE = 0.1
# Seconds between the runs of a check whose interval cannot be read.
FALLBACK_INTERVAL = 60.0


@dataclass
class _Entry:
    """A check's next run and its interval, in seconds of a monotonic clock."""

    due_at: float
    interval: float
    started: bool = False


class CheckSchedule:
    """The next run of each check in the agent's list, by check id."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        # The checks whose interval could not be read, each logged once.
        self._unreadable: set[str] = set()

    def due(self, checks: Sequence[BaseCheck], now: float) -> list[BaseCheck]:
        """The checks of `checks` to start now, each scheduled again an interval
        on. A run the agent was too late for is skipped, never made up, and a
        check no longer in `checks` is forgotten."""
        self._follow(checks, now)
        starting: list[BaseCheck] = []
        for check in checks:
            entry = self._entries[_key(check)]
            if entry.due_at > now:
                continue
            missed = math.floor((now - entry.due_at) / entry.interval)
            entry.due_at += (missed + 1) * entry.interval
            entry.started = True
            starting.append(check)
        return starting

    def seconds_left(self, now: float) -> float:
        """How long until the next check is due; infinity with no checks."""
        soonest = min((e.due_at for e in self._entries.values()), default=math.inf)
        return max(0.0, soonest - now)

    def _follow(self, checks: Iterable[BaseCheck], now: float) -> None:
        """Bring the entries to `checks`, spreading those that start afresh."""
        kept: dict[str, _Entry] = {}
        fresh: list[_Entry] = []
        for check in checks:
            key = _key(check)
            interval = self._interval(check, key)
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry(due_at=now, interval=interval)
                fresh.append(entry)
            elif entry.interval != interval:
                if entry.started:
                    entry.due_at += interval - entry.interval
                    if entry.due_at <= now:
                        fresh.append(entry)
                entry.interval = interval
            kept[key] = entry
        self._entries = kept
        self._unreadable &= kept.keys()
        for place, entry in enumerate(fresh):
            window = min(START_WINDOW, WINDOW_SHARE * entry.interval)
            entry.due_at = now + window * place / len(fresh)

    def _interval(self, check: BaseCheck, key: str) -> float:
        """The check's interval, or `FALLBACK_INTERVAL` when it holds none that
        can be used: one check's fault never keeps the others from their runs."""
        # swallowed-exceptions: whatever is wrong with this one check's settings,
        # it runs at the fallback and says so once.
        try:
            interval = float(check.config["interval"])
            if math.isfinite(interval) and interval > 0:
                return interval
        except Exception:
            interval = math.nan
        if key not in self._unreadable:
            self._unreadable.add(key)
            logger.warning(
                "Check has no usable interval: it runs at the fallback",
                extra={"check_name": check.name, "seconds": FALLBACK_INTERVAL},
            )
        return FALLBACK_INTERVAL


def _key(check: BaseCheck) -> str:
    return str(check.check_id)
