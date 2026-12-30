"""Loggers for LuxSwirl code, and the level defaults both services configure.

Logging itself is set up once per process by the fleet module each service
carries (`app/core/logging_config.py`, `configure_logging(...)`, called from the
entrypoint) — this module sets nothing up. It keeps the `get_logger` every
module already imports, and the third-party level defaults the entrypoints pass
as `configure_logging(levels=...)`.
"""

import logging
import os

# Every level's own number is at most 50.
_LEVEL_DIGITS = 3

# Third-party libraries that are noisy at INFO. Passed as `levels=`; an
# operator's per-module override (LOG__MODULE_LEVELS / LOG_MODULE_LEVELS) wins.
THIRD_PARTY_LEVELS: dict[str, str | int] = {
    "uvicorn.access": logging.WARNING,
    "sqlalchemy": logging.WARNING,
    "sqlalchemy.engine": logging.WARNING,
    "sqlalchemy.engine.Engine": logging.WARNING,
    "sqlalchemy.pool": logging.WARNING,
    "asyncpg": logging.WARNING,
    "aiomysql": logging.WARNING,
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "watchfiles": logging.WARNING,
    "alembic.runtime.migration": logging.WARNING,
}


def log_level(value: object) -> str | None:
    """`value` as the name or number of a log level; None when it is neither."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    try:
        level = str(value).strip().upper()
    except ValueError:  # a number of more digits than Python writes out
        return None
    is_number = level.isascii() and level.isdigit() and len(level) <= _LEVEL_DIGITS
    return level if is_number or level in logging.getLevelNamesMapping() else None


def given_log_level() -> str:
    """The level the environment names: `LOG__LEVEL`, else `LOG_LEVEL`, one that is empty
    or cannot be read as if not set; INFO when neither can."""
    given = (log_level(os.environ.get(name)) for name in ("LOG__LEVEL", "LOG_LEVEL"))
    return next((level for level in given if level), "INFO")


def get_logger(name: str = "luxswirl") -> logging.Logger:
    """The stdlib logger `name` (conventionally `luxswirl.<area>`)."""
    return logging.getLogger(name)
