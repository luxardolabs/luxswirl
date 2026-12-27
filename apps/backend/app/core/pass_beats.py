"""When this process's own loops last finished a pass.

The alert decision and delivery workers run in every server process and write nothing
when there is nothing to do, so a worker that fails at every pass looks, in the
database, like one with nothing to do. Each notes here that a pass ended well; what
says that alerting works (`PlatformHealthCoreService`, the alive call) asks for how long
none has. The memory of one process: another's loops are its own to judge.
"""

from time import monotonic

DECISIONS = "decisions"
DELIVERIES = "deliveries"

_ended: dict[str, float] = {}


def beat(loop: str) -> None:
    """The loop `loop` finished a pass, or started."""
    _ended[loop] = monotonic()


def seconds_since(loop: str) -> float | None:
    """How long ago the loop last finished a pass; None when it never started here."""
    ended = _ended.get(loop)
    return None if ended is None else monotonic() - ended


def forget() -> None:
    """Forget every loop, as a process that has just started."""
    _ended.clear()
