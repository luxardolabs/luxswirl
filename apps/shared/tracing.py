"""What a LuxSwirl trace says, and how one is carried from the agent to the server.

The tracing setup itself is the fleet module each service carries
(`app/core/telemetry.py`, never edited here). This holds what both services add to it:

- `exported_attributes`, the redactor both pass to `configure_tracing(redact=...)`: every
  attribute of every span, event and link goes through it before it leaves the process.
  It is a list of what may leave, each with the shape its value must have, so an attribute
  an instrumentor adds in a later version stays inside until it is listed. No check's
  target, header, body, script, answer, token or address is on it, and a statement goes
  with every literal in it replaced.
- The text a trace is continued by (`traceparent`, as the W3C writes it): an agent sends
  one with each result it measured under a trace, and the server keeps one beside each row
  that waits for a worker. `tracestate` and `baggage` are never read or sent: they are free
  text of whoever wrote them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from .log_redaction import scrub_text

# `00-<trace id>-<span id>-<flags>`: how long the text of a trace's place is.
TRACEPARENT_LENGTH = 55
_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")

# The longest text an attribute keeps.
_MAX_TEXT = 255
_MAX_STATEMENT = 4000

# ------------------------------------------------------------------ what may be exported

# One piece of a statement, whole: a comment, a name in quotes, a text in any of
# PostgreSQL's quotings, a number of its own (never a parameter's `$1`, nor a digit in a
# name). Read as one pattern, so a quote inside one piece never opens another.
_SQL_PIECE = re.compile(
    r"""
    (?P<comment> /\*.*?(?:\*/|\Z) | --[^\n]* )
    | (?P<name> "(?:[^"]|"")*" )
    | (?P<text> (?<![\w$])[eE]'(?:[^'\\]|''|\\.)*(?:'|\Z)
              | '(?:[^']|'')*(?:'|\Z)
              | (?<![\w$])\$(?P<tag>[A-Za-z_]\w*|)\$.*?(?:\$(?P=tag)\$|\Z) )
    | (?P<number> (?<![\w$.])(?:0[xob][\da-f_]+|\d[\d_]*(?:\.\d*)?(?:e[+-]?\d+)?|\.\d+) )
    """,
    re.VERBOSE | re.DOTALL | re.IGNORECASE,
)


def _sql_piece(piece: re.Match[str]) -> str:
    if piece["comment"] is not None:
        return ""
    if piece["name"] is not None:
        return piece[0]
    return "'?'" if piece["text"] is not None else "?"


def statement_shape(statement: str) -> str:
    """`statement` with no value in it: each text and number replaced, comments gone.
    Those bound to it are not in it, so what is left is the SQL the app wrote."""
    return _SQL_PIECE.sub(_sql_piece, statement)[:_MAX_STATEMENT]


def _statement(value: object) -> str | None:
    return statement_shape(value) if isinstance(value, str) else None


def _origin(value: object) -> str | None:
    """A URL as its scheme, host and port."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _text(value: object) -> str | None:
    """A name someone gave: with any credential in it masked, as in the log."""
    return scrub_text(value)[:_MAX_TEXT] if isinstance(value, str) else None


def _matching(pattern: str) -> Callable[[object], str | None]:
    """A text that is `pattern` whole, and nothing else."""
    shape = re.compile(pattern)

    def kept(value: object) -> str | None:
        return value if isinstance(value, str) and shape.fullmatch(value) else None

    return kept


def _number(value: object) -> int | float | None:
    """A figure, or a flag."""
    return value if isinstance(value, int | float) else None


def _number_or_status(value: object) -> int | float | str | None:
    return value if isinstance(value, int) else _STATUS(value)


_STATUS = _matching(r"\d{3}")
# A type, a function, a word of a fixed set: `asyncpg.exceptions.DataError`, `timeout`.
_WORD = _matching(r"[A-Za-z_][\w.\-<>]{0,150}")
_UUID = _matching(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_HOST = _matching(r"[\w.\-:\[\]]{1,255}")
_METHOD = _matching(
    r"GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS|TRACE|CONNECT|QUERY|_OTHER"
)
# The app's own route: `/api/v1/admin/checks/{check_id}`.
_ROUTE = _matching(r"/[\w/{}.:\-]{0,255}")
# A frame of a file on the disk. One of code made at run time (`<string>`, as a check's
# script is) names what its writer called things.
_FRAME = re.compile(r'  File "[^"<>\n]+", line \d+, in [\w<>]+')


def _stacktrace(value: object) -> str | None:
    """The types and frames of an exception (built by the telemetry module from the
    exception itself, `exception_text="withhold"`), but those of code made at run time."""
    if not isinstance(value, str):
        return None
    return "\n".join(
        line
        for line in value.split("\n")
        if not line.startswith("  ") or _FRAME.fullmatch(line)
    )


# Every attribute that leaves, and the shape of its value. A URL, path, query, header,
# client address and user agent have no line here but as an origin or a route.
_EXPORTED: dict[str, Callable[[object], Any]] = {
    # HTTP, by both conventions the instrumentors write
    "http.method": _METHOD,
    "http.request.method": _METHOD,
    "http.route": _ROUTE,
    "http.scheme": _WORD,
    "url.scheme": _WORD,
    "http.status_code": _number_or_status,
    "http.response.status_code": _number_or_status,
    "http.url": _origin,
    "url.full": _origin,
    "server.address": _HOST,
    "server.port": _number,
    "net.peer.name": _HOST,
    # The database, never a user's name
    "db.system": _WORD,
    "db.system.name": _WORD,
    "db.operation": _WORD,
    "db.operation.name": _WORD,
    "db.name": _WORD,
    "db.namespace": _WORD,
    "db.statement": _statement,
    "db.query.text": _statement,
    # The app's own spans
    "code.function.name": _WORD,
    "service.name": _WORD,
    "check.id": _UUID,
    "check.name": _text,
    "check.type": _WORD,
    "check.success": _number,
    "check.attempts": _number,
    "check.latency_ms": _number,
    "agent.id": _UUID,
    "report.results": _number,
    "report.stored": _number,
    "report.outcome": _WORD,
    "notification.id": _UUID,
    "notification.provider_type": _WORD,
    "notification.attempt": _number,
    "notification.status": _WORD,
    "notification.reached": _number,
    "job.key": _WORD,
    # What failed: types and frames, never a message
    "error.type": lambda value: _WORD(value) or _STATUS(value),
    "exception.type": _WORD,
    "exception.message": _WORD,
    "exception.stacktrace": _stacktrace,
    "exception.escaped": lambda value: _number(value) or _WORD(value),
    "status.description": _WORD,
}


def exported_attributes(attributes: dict[str, Any]) -> Mapping[str, Any]:
    """The redactor: of `attributes`, those listed whose value has its shape."""
    out: dict[str, Any] = {}
    for key, value in attributes.items():
        shape = _EXPORTED.get(key)
        if shape is None:
            continue
        kept = shape(value)
        if kept is not None:
            out[key] = kept
    return out


# ------------------------------------------------------------ a trace, from one to the next


def exporting() -> bool:
    """Whether this process records spans: nothing is stored or sent for a trace that
    nobody reads."""
    return isinstance(trace.get_tracer_provider(), TracerProvider)


def traceparent_of(context: SpanContext) -> str | None:
    """`context` as a `traceparent`, or None when it is of no trace."""
    if not context.is_valid:
        return None
    flags = int(context.trace_flags) & TraceFlags.SAMPLED
    return f"00-{context.trace_id:032x}-{context.span_id:016x}-{flags:02x}"


def current_traceparent() -> str | None:
    """Where the current trace is, or None outside one."""
    return traceparent_of(trace.get_current_span().get_span_context())


def span_context(traceparent: object) -> SpanContext | None:
    """The place a `traceparent` names, or None for anything else: it is read from
    requests and stored rows, and one that says nothing costs nothing."""
    if not isinstance(traceparent, str):
        return None
    found = _TRACEPARENT.fullmatch(traceparent)
    if found is None:
        return None
    context = SpanContext(
        trace_id=int(found[1], 16),
        span_id=int(found[2], 16),
        is_remote=True,
        trace_flags=TraceFlags(int(found[3], 16) & TraceFlags.SAMPLED),
    )
    return context if context.is_valid else None


def continued(context: SpanContext | None) -> Context:
    """A context in which the next span goes on from `context`, or starts a trace."""
    if context is None:
        return Context()
    return trace.set_span_in_context(NonRecordingSpan(context), Context())
