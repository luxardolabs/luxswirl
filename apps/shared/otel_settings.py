"""The operator's OTEL_ settings, made safe before OpenTelemetry reads any.

OpenTelemetry reads dozens, some as its modules are imported and some at each request,
and raises on many a value it cannot use, where nothing can go on without it: a server
that sends nothing would not start either. So it is left the settings in `_READ` alone,
which are read as the export is set up, where a refusal is said and costs the export
(`otlp.refused_settings_said`). What the others say is LuxSwirl's own to decide
(`tracing.py`, `otlp.py`). Each app's `__init__.py` calls `settle`, since that runs before
any other import of the app's.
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
# The settings OpenTelemetry is left to read, by name or by how their names begin: where
# to send, what, how much of it and under which name.
_READ = (
    "OTEL_BSP_",
    "OTEL_EXPORTER_OTLP_",
    "OTEL_METRICS_EXPORTER",
    "OTEL_METRIC_EXPORT_INTERVAL",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_SDK_DISABLED",
    "OTEL_SERVICE_NAME",
    "OTEL_TRACES_EXPORTER",
    "OTEL_TRACES_SAMPLER",
)


def settle() -> None:
    """Have the environment hold only what OpenTelemetry can be left to read."""
    for name in list(os.environ):
        if name.startswith("OTEL_") and not name.startswith(_READ):
            del os.environ[name]
    # Each app sets its own way to name a trace.
    os.environ["OTEL_PROPAGATORS"] = "none"
    # A report's one statement inserts thousands of rows, and is as long.
    os.environ["OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT"] = str(LONGEST_TEXT)
    for name in _TIMEOUTS:
        # swallowed-exceptions: one that is no number is the exporters' to say.
        try:
            within = float(os.environ.get(name) or 0) <= LONGEST_TRY_SECONDS
        except ValueError:
            continue
        if not within:
            os.environ[name] = str(LONGEST_TRY_SECONDS)
