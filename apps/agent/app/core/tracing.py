"""The agent's traces: a check's run, a report, a heartbeat.

A run of a check is a trace of its own. Its place (`traceparent`) goes with its result,
into the report, onto the agent's disk when the report cannot be sent, and into the
server, which goes on with it as it decides the result's alerts and sends their
notifications. A report holds the results of many runs, so it is a trace of its own too,
linked to each run it carries.

Only the clients that talk to the LuxSwirl server are instrumented (`traced`), never a
check's: what a check sends its target stays as it was, and names no trace. Spans leave
by `app/core/telemetry.py`, through `app.shared.tracing.exported_attributes`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import httpx
from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagators.textmap import (
    CarrierT,
    Getter,
    Setter,
    TextMapPropagator,
    default_getter,
    default_setter,
)
from opentelemetry.trace import Status, StatusCode

from app.shared.tracing import (
    current_traceparent,
    exporting,
    span_context,
    traceparent_of,
)

# The runs a report's span links to: a span keeps 128 links at most.
_MAX_LINKS = 100
_TRACEPARENT = "traceparent"


class OutgoingTraceContext(TextMapPropagator):
    """Names the trace in the agent's requests to the server, as `traceparent` alone,
    and reads none: nobody calls an agent."""

    def extract(
        self,
        carrier: CarrierT,
        context: Context | None = None,
        getter: Getter[CarrierT] = default_getter,
    ) -> Context:
        return context if context is not None else Context()

    def inject(
        self,
        carrier: CarrierT,
        context: Context | None = None,
        setter: Setter[CarrierT] = default_setter,
    ) -> None:
        here = traceparent_of(trace.get_current_span(context).get_span_context())
        if here is not None:
            setter.set(carrier, _TRACEPARENT, here)

    @property
    def fields(self) -> set[str]:
        return {_TRACEPARENT}


def name_traces_to_the_server() -> None:
    """Have the instrumented clients send `traceparent`, and no `baggage`."""
    propagate.set_global_textmap(OutgoingTraceContext())


def traced(client: httpx.AsyncClient) -> httpx.AsyncClient:
    """`client`, a client of the LuxSwirl server, with a span for each request while
    this agent sends traces."""
    if exporting():
        HTTPXClientInstrumentor.instrument_client(client)
    return client


def name_run(check_id: object, name: str, check_type: object) -> None:
    """Say on the current span which check runs."""
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attributes(
            {
                "check.id": str(check_id),
                "check.name": name,
                "check.type": str(check_type),
            }
        )


def finish_run(result: dict[str, Any], agent_id: str) -> None:
    """Say on the run's span how it went, and in its result where its trace is.

    A failing check fails its span, by the kind of failure alone: its error quotes what
    the target said.
    """
    traceparent = current_traceparent()
    if traceparent is None:
        return
    result[_TRACEPARENT] = traceparent
    span = trace.get_current_span()
    metrics = result.get("metrics")
    attempts = metrics.get("attempts") if isinstance(metrics, dict) else None
    span.set_attributes(
        {
            "agent.id": agent_id,
            "check.success": bool(result.get("success")),
            "check.attempts": attempts if isinstance(attempts, int) else 1,
        }
    )
    latency = result.get("latency_ms")
    if isinstance(latency, int | float):
        span.set_attribute("check.latency_ms", latency)
    if not result.get("success"):
        kind = str(result.get("error_kind") or result.get("error_type") or "failed")
        span.set_attribute("error.type", kind)
        span.set_status(Status(StatusCode.ERROR, kind))


def link_runs(results: Iterable[Mapping[str, Any]]) -> None:
    """Link the current span, a report's, to the runs whose results it carries."""
    span = trace.get_current_span()
    if not span.is_recording():
        return
    linked = 0
    for result in results:
        run = span_context(result.get(_TRACEPARENT))
        if run is None:
            continue
        span.add_link(run)
        linked += 1
        if linked == _MAX_LINKS:
            return


def finish_report(outcome: str, *, taken: bool) -> None:
    """Say on the report's span what became of it; one tried again says the last."""
    span = trace.get_current_span()
    if not span.is_recording():
        return
    span.set_attribute("report.outcome", outcome)
    if taken:
        span.set_status(Status(StatusCode.OK))
        return
    span.set_attribute("error.type", outcome)
    span.set_status(Status(StatusCode.ERROR, outcome))
