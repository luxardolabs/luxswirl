"""The MCP library's log lines, without what a caller sent.

The library logs a message it cannot read with parts of the message in it, an unknown
tool by its whole name and, at DEBUG, every message whole. All of that is the caller's to
choose: it can hold a password, or be long enough to push every other line out of the log.
So a line of the library's says where in it that was and, for an error, what kind and where
it was raised; the few that say nothing of a message (`KEPT_LINES`) are kept as they are.

It is done as a record is made (`logging.setLogRecordFactory`), not by a filter on a
logger: a filter sees only what is logged on its own logger, so it misses each one the
library makes later. Fields a caller adds (`extra=`) come after that; the parts of the
library this server runs add none (`tests/test_library_log.py`).
"""

import logging
import sys
from pathlib import Path
from types import TracebackType
from typing import Any

import mcp

_LIBRARY = str(Path(mcp.__file__).parent) + "/"
_LOGGERS = "mcp."

# The library's own words for what goes well, which hold nothing of a message: a request
# is named by its type.
KEPT_LINES = frozenset(
    {
        "StreamableHTTP session manager started",
        "StreamableHTTP session manager shutting down",
        "Stateless mode: Creating new transport for this request",
        "Processing request of type %s",
        "Dispatching request of type %s",
        "Dispatching notification of type %s",
        "Response sent",
        "Read stream closed by client",
        "Terminating session: None",
    }
)
# How many of a group's errors a line names.
_ERRORS_NAMED = 5


def _kind(error: BaseException) -> str:
    """The error's type, and those it is a group of; never its text."""
    kind = type(error).__name__
    if not isinstance(error, BaseExceptionGroup):
        return kind
    named = ", ".join(type(one).__name__ for one in error.exceptions[:_ERRORS_NAMED])
    return f"{kind} of {named}"


def _raised_at(traceback: TracebackType | None) -> str:
    if traceback is None:
        return ""
    while traceback.tb_next is not None:
        traceback = traceback.tb_next
    file = Path(traceback.tb_frame.f_code.co_filename).name
    return f" raised at {file} line {traceback.tb_lineno}"


def _hold(record: logging.LogRecord) -> None:
    """Leave of `record` its place in the library and the kind of error it tells of."""
    said = record.msg
    if isinstance(said, str) and said in KEPT_LINES and not record.exc_info:
        return
    # A line about an error often has it in its text alone: then it is the one handled now.
    error = (record.exc_info or sys.exc_info())[1]
    file = record.pathname
    if file.startswith(_LIBRARY):
        file = f"mcp/{file.removeprefix(_LIBRARY)}"
    said = f"MCP library: {file} line {record.lineno}"
    if error is not None:
        said += f", {_kind(error)}{_raised_at(error.__traceback__)}"
    record.msg = said
    record.args = ()
    record.exc_info = record.exc_text = None


def library_record(*args: Any, **kwargs: Any) -> logging.LogRecord:
    """A log record as `logging` makes it, held to the above when it is the library's."""
    record = logging.LogRecord(*args, **kwargs)
    if record.pathname.startswith(_LIBRARY) or f"{record.name}.".startswith(_LOGGERS):
        _hold(record)
    return record


def hold_library_lines() -> None:
    """Hold every line the library writes from now on, whichever logger it is on."""
    logging.setLogRecordFactory(library_record)
