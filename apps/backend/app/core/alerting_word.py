"""Whether this server could tell anybody of an outage, as last worked out.

A loop works it out beside the requests (`app/background/alerting_word_worker.py`), and
the answer to a heartbeat of an agent that watches the server reads it here: from
memory, so that a heartbeat runs no statement for it and waits for none, whatever the
database is doing. A loop that has not worked it out lately, since the database holds
it up, is itself a reason. The memory of one process, as `pass_beats`.
"""

from collections.abc import Sequence
from time import monotonic

# How long what was worked out holds: three rounds of the loop, and what one may take.
HOLDS_FOR = 120.0
# How long after its start a server says nothing bad of itself: its first passes are
# still to come, and an update would read as trouble.
SETTLES_WITHIN = 120.0

UNKNOWN = "it cannot find out whether alerts are being sent"

_started: float | None = None
_worked_out: tuple[float, tuple[str, ...]] | None = None


def start() -> None:
    """The loop starts, with nothing worked out."""
    global _started, _worked_out
    _started, _worked_out = monotonic(), None


def forget() -> None:
    """Forget all of it, as a process whose loop has not started."""
    global _started, _worked_out
    _started = _worked_out = None


def note(reasons: Sequence[str]) -> None:
    """What keeps the server from telling anybody; nothing when it could."""
    global _worked_out
    _worked_out = (monotonic(), tuple(reasons))


def cannot_alert() -> list[str] | None:
    """What keeps the server from telling anybody of an outage, empty when nothing
    does; None while it has only just started and does not know."""
    if _started is None:
        return None
    now = monotonic()
    if _worked_out is not None and now - _worked_out[0] <= HOLDS_FOR:
        reasons = list(_worked_out[1])
    else:
        reasons = [UNKNOWN]
    if reasons and now - _started < SETTLES_WITHIN:
        return None
    return reasons
