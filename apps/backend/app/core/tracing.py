"""The server's traces: a request, a decision, a delivery, a scheduled job.

Spans leave by `app/core/telemetry.py`, through `app.shared.tracing.exported_attributes`.
This holds what the server adds to it:

- **One story over several workers.** A result is decided by another task than the report
  that brought it, and its notification sent by a third, each later, perhaps by another
  server process. So the trace is kept beside the row each waits in
  (`alert_decision_queue.traceparent`, `notification_logs.traceparent`) and `following`
  goes on with it. It goes on in the same trace, not in one linked to it: a decision has
  the one result it was taken on, and a delivery the one decision, so the trace reads from
  the check's run to its notification. A report holds the results of many runs, so there
  the two traces are linked (`handed_over`).
- **Whose trace a request joins** (`IncomingTraceContext`): an agent's, on the agent
  protocol alone. Anybody else's `traceparent` is not read.
- **Statements and service methods are steps** (`StatementsInATrace`,
  `steps_begin_no_trace`): one that belongs to nothing traced, as the workers' polls are,
  is no trace of its own. A trace begins with a request, with a span told to
  (`create_service_span(..., root=True)`: a scheduled job) or with `following`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from types import ModuleType
from typing import Any
from uuid import UUID

from opentelemetry import trace
from opentelemetry.context import Context, attach, detach
from opentelemetry.instrumentation import asgi
from opentelemetry.propagators.textmap import (
    CarrierT,
    Getter,
    Setter,
    TextMapPropagator,
    default_getter,
    default_setter,
)
from opentelemetry.trace import (
    INVALID_SPAN,
    Span,
    SpanKind,
    Status,
    StatusCode,
    Tracer,
    TracerProvider,
)
from opentelemetry.util import types
from opentelemetry.util._decorator import _AgnosticContextManager

from app.core.telemetry import create_service_span, set_span_attribute
from app.shared.tracing import (
    continued,
    current_traceparent,
    exporting,
    span_context,
)

# Requests that are no story: the probes, a scrape, a page's files. Each pattern is
# searched in the full URL, so each is anchored to the path's start.
UNTRACED_URLS = (
    r"^https?://[^/]+/health(?:/ready)?$,^https?://[^/]+/metrics/?$,"
    r"^https?://[^/]+/static/"
)
_AGENT_PROTOCOL = "/api/v1/agent/"
_TRACEPARENT = "traceparent"
# The results of one report that are marked in their own traces: a span each.
_MAX_HANDED_OVER = 100


class IncomingTraceContext(TextMapPropagator):
    """Reads the trace an agent's request belongs to, and names none in a request the
    server makes.

    A `traceparent` says which trace a request is filed under and whether it is recorded
    at all, so one from a stranger is not read: only the agent protocol's requests join a
    trace, and one that says "not sampled" starts its own, so nobody asks not to be seen.
    What the server calls (a webhook, Home Assistant) is not its own, and learns nothing
    of its traces.
    """

    def extract(
        self,
        carrier: CarrierT,
        context: Context | None = None,
        getter: Getter[CarrierT] = default_getter,
    ) -> Context:
        nothing = context if context is not None else Context()
        # The ASGI instrumentation hands over the request's scope.
        path = carrier.get("path") if isinstance(carrier, dict) else None
        if not isinstance(path, str) or not path.startswith(_AGENT_PROTOCOL):
            return nothing
        sent = getter.get(carrier, _TRACEPARENT) or []
        caller = span_context(sent[0]) if len(sent) == 1 else None
        if caller is None or not caller.trace_flags.sampled:
            return nothing
        return trace.set_span_in_context(trace.NonRecordingSpan(caller), nothing)

    def inject(
        self,
        carrier: CarrierT,
        context: Context | None = None,
        setter: Setter[CarrierT] = default_setter,
    ) -> None:
        """Nothing is named (see the class)."""

    @property
    def fields(self) -> set[str]:
        return {_TRACEPARENT}


class _TracerInATrace(Tracer):
    """Starts a span inside a trace alone."""

    def __init__(self, tracer: Tracer) -> None:
        self._tracer = tracer

    @staticmethod
    def _outside(context: Context | None) -> bool:
        return not trace.get_current_span(context).get_span_context().is_valid

    def start_span(
        self,
        name: str,
        context: Context | None = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: types.Attributes = None,
        links: Any = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
    ) -> Span:
        if self._outside(context):
            return INVALID_SPAN
        return self._tracer.start_span(
            name,
            context,
            kind,
            attributes,
            links,
            start_time,
            record_exception,
            set_status_on_exception,
        )

    def start_as_current_span(
        self,
        name: str,
        context: Context | None = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: types.Attributes = None,
        links: Any = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
        end_on_exit: bool = True,
    ) -> _AgnosticContextManager[Span]:
        if self._outside(context):
            return trace.use_span(INVALID_SPAN)
        return self._tracer.start_as_current_span(
            name,
            context,
            kind,
            attributes,
            links,
            start_time,
            record_exception,
            set_status_on_exception,
            end_on_exit,
        )


class _TracerOfSteps(_TracerInATrace):
    """Starts a span inside a trace, or one told to begin a trace: that one is given a
    context, an empty one."""

    @staticmethod
    def _outside(context: Context | None) -> bool:
        return context is None and _TracerInATrace._outside(None)


def steps_begin_no_trace(telemetry: ModuleType, provider: TracerProvider) -> None:
    """Have the service spans of `telemetry`, the emitted module, belong to a trace: every
    service method has one, and the workers call those each second with nothing to do."""
    vars(telemetry)["_tracer"] = _TracerOfSteps(provider.get_tracer(telemetry.__name__))


class StatementsInATrace(TracerProvider):
    """The tracer provider of an instrumentation whose spans are steps of something: one
    that belongs to no trace is not recorded."""

    def __init__(self, provider: TracerProvider) -> None:
        self._provider = provider

    def get_tracer(
        self,
        instrumenting_module_name: str,
        instrumenting_library_version: str | None = None,
        schema_url: str | None = None,
        attributes: types.Attributes = None,
    ) -> Tracer:
        return _TracerInATrace(
            self._provider.get_tracer(
                instrumenting_module_name,
                instrumenting_library_version,
                schema_url,
                attributes,
            )
        )


def read_any_header() -> None:
    """Have the request instrumentation read any bytes a stranger sends as a header. It
    reads those that are no UTF-8 as Python escapes, and raises on half of one, which
    answers the request with a 500."""

    def text(value: bytes) -> str:
        return value.decode("utf-8", errors="replace")

    vars(asgi)["_decode_header_item"] = text


def _say(attributes: Mapping[str, object]) -> None:
    for key, value in attributes.items():
        set_span_attribute(key, value)


@asynccontextmanager
async def following(
    traceparent: str | None, component: str, operation: str, **attributes: object
) -> AsyncIterator[Span]:
    """A span that goes on with the trace `traceparent` names, whatever task began it,
    or starts one of its own."""
    place = span_context(traceparent)
    token = attach(continued(place))
    try:
        with create_service_span(component, operation, root=place is None) as span:
            _say(attributes)
            yield span
    finally:
        detach(token)


def handed_over(
    traceparent: str, component: str, operation: str, **attributes: object
) -> str | None:
    """Mark, in the trace `traceparent` names, that the request under way took over what
    it is about, linked to that request; the place to go on from."""
    here = trace.get_current_span().get_span_context()
    place = span_context(traceparent)
    token = attach(continued(place))
    try:
        with create_service_span(component, operation, root=place is None) as span:
            _say(attributes)
            if here.is_valid:
                span.add_link(here)
            return current_traceparent()
    finally:
        detach(token)


def taken_over[K](
    keys: Iterable[tuple[UUID, K]], traces: Mapping[tuple[UUID, K], str]
) -> dict[tuple[UUID, K], str]:
    """The trace the decision of each result goes on with, by the result's key.

    A result measured under a trace (`traces`) goes on with that one, in which the report
    that brought it is marked; past `_MAX_HANDED_OVER` a report it is not, so that one with
    a backlog adds no more. Any other goes on with the report's own: its agent sends no
    traces, and the story then begins as the server takes the result.
    """
    if not exporting():
        return {}
    request = current_traceparent()
    out: dict[tuple[UUID, K], str] = {}
    marked = 0
    for key in keys:
        run = traces.get(key)
        if run is not None and marked < _MAX_HANDED_OVER:
            marked += 1
            run = (
                handed_over(
                    run, "AlertDecisionCoreService", "queue", **{"check.id": key[0]}
                )
                or run
            )
        follow = run or request
        if follow is not None:
            out[key] = follow
    return out


def fail_span(span: Span, kind: str) -> None:
    """Mark `span` failed by the kind of failure alone."""
    span.set_attribute("error.type", kind)
    span.set_status(Status(StatusCode.ERROR, kind))


__all__ = [
    "UNTRACED_URLS",
    "IncomingTraceContext",
    "StatementsInATrace",
    "exporting",
    "fail_span",
    "following",
    "handed_over",
    "read_any_header",
    "steps_begin_no_trace",
    "taken_over",
]
