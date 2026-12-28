"""How many errors and warnings the agent logged, for its heartbeats.

A handler on the agent's own loggers (`luxswirl.*`) counts what is logged and keeps the
last error's text, credentials masked as every log line's are and any character the
server could not store replaced: it would refuse the whole heartbeat for it. It writes
nothing and sets no logging up. A heartbeat says what was logged since the one the server last took:
one that fails says nothing, and the next says it all.
"""

import logging
from typing import NamedTuple

from app.agent.result_limits import sendable
from app.shared.log_redaction import scrub_text

# The logger every logger of the agent's own is under.
_OWN = "luxswirl"
# The most of an error's text a heartbeat carries.
_LONGEST = 1000


class Counted(NamedTuple):
    """What was logged since the agent started."""

    errors: int = 0
    warnings: int = 0
    last_error: str | None = None


class ErrorCounts(logging.Handler):
    """Counts the agent's errors and warnings as they are logged."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._counted = Counted()
        self._told = Counted()

    def watch(self) -> None:
        """Count from now on (once: a second call adds nothing)."""
        logging.getLogger(_OWN).addHandler(self)

    def leave(self) -> None:
        """Count no more."""
        logging.getLogger(_OWN).removeHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        errors, warnings, last = self._counted
        if record.levelno < logging.ERROR:
            self._counted = Counted(errors, warnings + 1, last)
            return
        text = last
        try:
            text = sendable(scrub_text(record.getMessage())[:_LONGEST])
        # swallowed-exceptions: a record whose own arguments do not fit its message is
        # still an error logged; it is counted without its text.
        except Exception:
            text = None
        self._counted = Counted(errors + 1, warnings, text)

    def now(self) -> Counted:
        """All counted so far: what `told` is given once a heartbeat is taken."""
        return self._counted

    def since_told(self, now: Counted) -> dict[str, int | str | None]:
        """What a heartbeat says of what was logged since the last one taken."""
        errors = now.errors - self._told.errors
        return {
            "errors_since_last_heartbeat": errors,
            "warnings_since_last_heartbeat": now.warnings - self._told.warnings,
            "last_error_message": now.last_error if errors else None,
        }

    def told(self, now: Counted) -> None:
        """The server took a heartbeat that said `now`."""
        self._told = now
