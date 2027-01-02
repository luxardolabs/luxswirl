"""The agent's traces: a check's run, a report, a heartbeat.

A run of a check is a trace of its own. Its place (`traceparent`) goes with its result,
into the report, onto the agent's disk when the report cannot be sent, and into the
server, which goes on with it as it decides the result's alerts and sends their
notifications. A report holds the results of many runs, so it is a trace of its own too,
linked to each run it carries.

Each request is a span, opened where it is sent (`create_client_span`). Only the clients
that talk to the LuxSwirl server name the trace in it (`traced`), never a check's: what a
check sends its target stays as it was. Spans leave by `app/core/telemetry.py`, through `app.shared.tracing.exported_attributes`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import httpx
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from app.shared.tracing import (
    current_traceparent,
    exporting,
    span_context,
)

# The runs a report's span links to: a span keeps 128 links at most.
_MAX_LINKS = 100
_TRACEPARENT = "traceparent"


async def _name_the_trace(request: httpx.Request) -> None:
    """Say in a request which trace it belongs to, as `traceparent` alone."""
    traceparent = current_traceparent()
    if traceparent is not None:
        request.headers[_TRACEPARENT] = traceparent
    trace.get_current_span().set_attribute("http.request.method", request.method)


async def _say_the_answer(response: httpx.Response) -> None:
    """Say on a request's span what it was answered: an error fails it."""
    span, code = trace.get_current_span(), response.status_code
    span.set_attribute("http.response.status_code", code)
    if code >= 400:
        span.set_attribute("error.type", str(code))
        span.set_status(Status(StatusCode.ERROR))


def traced(client: httpx.AsyncClient) -> httpx.AsyncClient:
    """`client`, a client of the LuxSwirl server, whose requests name the trace of the
    span they are sent in while this agent sends traces."""
    if exporting():
        client.event_hooks = {
            "request": [*client.event_hooks["request"], _name_the_trace],
            "response": [*client.event_hooks["response"], _say_the_answer],
        }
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
