"""The server's arguments to `configure_logging()`, built in one place.

`app/main.py` installs logging with these; so does `alembic/env.py`, which runs
inside the server process when the test harness (or a startup upgrade) migrates
in-process. Both must install the same thing, or whichever ran last would win.
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.core.telemetry import current_trace_ids
from app.shared.log_redaction import scrub
from app.shared.logger import THIRD_PARTY_LEVELS


def logging_options() -> dict[str, Any]:
    """`configure_logging(**logging_options())` for the server process."""
    return {
        "service": "luxswirl",
        "version": settings.app_version,
        "level": settings.logging.level,
        # Code defaults, then the operator's LOG__MODULE_LEVELS on top
        # (LOG_MODULE_LEVELS, which the module applies last, wins over both).
        "levels": {**THIRD_PARTY_LEVELS, **settings.logging.module_levels},
        # The one environment setting (SERVER__ENVIRONMENT), the one every
        # production guard reads.
        "environment": settings.server.environment,
        "redact": scrub,
        # A line written inside a span carries its trace_id and span_id.
        "trace_ids": current_trace_ids,
    }
