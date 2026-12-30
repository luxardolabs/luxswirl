"""The libraries' log lines, without what a caller sent or advice that is wrong here.

The MCP library logs a message it cannot read with parts of the message in it, an unknown
tool by its whole name and, at DEBUG, every message whole. All of that is the caller's to
choose: it can hold a password, or be long enough to push every other line out of the log.
So a line of the library's says where in it that was and, for an error, what kind and where
it was raised; the few that say nothing of a message (`KEPT_LINES`) are kept as they are.

It is a filter on the handlers of the root logger, where every line the process writes ends
up: a filter on a logger sees only what is logged on that one, so it misses each logger
the library makes later. `configure_logging()` makes that handler anew, so this follows it.

uvicorn answers a websocket handshake with advice to install a library for one, which no
page here is. That one line of its logger is dropped; the rest it warns of is kept.
"""

import logging
import sys
from pathlib import Path
from types import TracebackType

import mcp

_LIBRARY = str(Path(mcp.__file__).parent) + "/"
_LOGGERS = "mcp."
_WEBSOCKET_ADVICE = "No supported WebSocket library detected."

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
# What a record has of its own, and what the logging and tracing modules put on it; anything
# else is a field the line was given (`extra=`).
_OWN_FIELDS = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
    "otelTraceID",
    "otelSpanID",
    "_log_field_keys",
}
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
    kept = isinstance(record.msg, str) and record.msg in KEPT_LINES
    fields = vars(record).keys() - _OWN_FIELDS
    if kept and not (record.exc_info or record.stack_info or fields):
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
    record.exc_info = record.exc_text = record.stack_info = None
    for field in fields:
        delattr(record, field)


class _LibraryLines(logging.Filter):
    """Holds each line of the library's to the above; every other one is left as it is."""

    def filter(self, record: logging.LogRecord) -> bool:
        name = f"{record.name}."
        if record.pathname.startswith(_LIBRARY) or name.startswith(_LOGGERS):
            _hold(record)
        return True


def _is_not_websocket_advice(record: logging.LogRecord) -> bool:
    return not str(record.msg).startswith(_WEBSOCKET_ADVICE)


def hold_library_lines() -> None:
    """Hold every line the libraries write from now on, whichever logger it is on. Called
    once `configure_logging()` has put its handler on the root logger."""
    for handler in logging.getLogger().handlers:
        if not any(isinstance(one, _LibraryLines) for one in handler.filters):
            handler.addFilter(_LibraryLines())
    logging.getLogger("uvicorn.error").addFilter(_is_not_websocket_advice)
