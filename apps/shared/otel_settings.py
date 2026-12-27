"""The operator's OTEL_ settings, made safe before OpenTelemetry reads any.

Some are read as its modules are imported, or at each request, and one they refuse then
raises where nothing can go on without it. What those say is LuxSwirl's own to decide
(`tracing.py`, `otlp.py`), so they are answered here instead. Each app's `__init__.py`
calls `settle`, since that runs before any other import of the app's.
"""

from __future__ import annotations

import os

# The longest one try takes, whatever a timeout says: OpenTelemetry counts it in
# milliseconds and its Python exporters in seconds, so 10000 is easily written.
LONGEST_TRY_SECONDS = 60.0
# The longest text a span keeps while it waits. A sent one keeps no more.
LONGEST_TEXT = 4000

_TIMEOUTS = (
    "OTEL_EXPORTER_OTLP_TIMEOUT",
    "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT",
    "OTEL_EXPORTER_OTLP_METRICS_TIMEOUT",
)
# Who provides the spans and metrics: the app does.
_PROVIDERS = ("OTEL_PYTHON_TRACER_PROVIDER", "OTEL_PYTHON_METER_PROVIDER")
# Which headers a span carries: none, so there is no pattern to read.
_CAPTURED = "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_"


def settle() -> None:
    """Have the environment hold only what OpenTelemetry can be left to read."""
    # Each app sets its own way to name a trace.
    os.environ["OTEL_PROPAGATORS"] = "none"
    for name in list(os.environ):
        if name in _PROVIDERS or name.startswith(_CAPTURED):
            del os.environ[name]
    for name in _TIMEOUTS:
        # swallowed-exceptions: one that is no number is the exporters' to say.
        try:
            within = float(os.environ.get(name) or 0) <= LONGEST_TRY_SECONDS
        except ValueError:
            continue
        if not within:
            os.environ[name] = str(LONGEST_TRY_SECONDS)
    # A report's one statement inserts thousands of rows, and is as long.
    os.environ.setdefault("OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT", str(LONGEST_TEXT))
