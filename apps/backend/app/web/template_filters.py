"""
Jinja2 template filters for the web UI.
"""

import hashlib
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jinja2 import Environment, Undefined, pass_eval_context
from jinja2.filters import do_xmlattr
from jinja2.nodes import EvalContext

from app.core.agent_processes import far_over
from app.core.agent_tags import tags_digest
from app.core.clock_lead import clock_refusing, future_refusal_recent, shown_minutes
from app.core.config import settings
from app.core.display_settings import current_display_settings
from app.core.percent import shown_percent
from app.core.target_origin import shown_target
from app.models.enum_model import UserRole
from app.schemas.pagination_schema import paginated_url
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.template_filters")

# Abbreviation mapping for the timeago filter
_TIME_UNITS = [
    (604800, "w"),
    (86400, "d"),
    (3600, "h"),
    (60, "m"),
    (1, "s"),
]


def format_datetime(
    dt: datetime | str | None,
    format_str: str | None = None,
    timezone: str | None = None,
    include_date: bool = False,
    date_only: bool = False,
    seconds: bool = False,
) -> str:
    """
    Format a datetime with timezone conversion using user preferences.

    All datetimes in the database are UTC. This filter converts them
    to the display timezone and formats using configured date/time preferences.

    Args:
        dt: Datetime object or ISO string to format
        format_str: Optional explicit strftime format (overrides settings)
        timezone: Target timezone name (default: uses cached setting from database)
        include_date: If True, includes date + time; if False, time only
        seconds: If True, the time to the second: for runs a minute may hold
            several of.
        date_only: If True, the date alone — for a field where a time would be
            noise (when a key was created, when it was revoked). Wins over
            include_date.

    Returns:
        Formatted datetime string

    Examples:
        {{ check.last_failure_at | format_datetime }}  # Uses settings (time only)
        {{ check.last_failure_at | format_datetime(include_date=True) }}  # Date + time
        {{ check.last_failure_at | format_datetime("%Y-%m-%d %I:%M%p") }}  # Custom format
        {{ key.created_at | format_datetime(date_only=True) }}  # Date, no time
    """
    if dt is None:
        return "-"

    # Convert ISO string to datetime if needed
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))

    display = current_display_settings()
    # The configured timezone, unless one is given
    if timezone is None:
        timezone = display.timezone

    # Convert UTC to target timezone (with fallback to UTC if invalid)
    try:
        tz = ZoneInfo(timezone)
    except ZoneInfoNotFoundError, ValueError:
        logger.debug("Unknown timezone, showing UTC", extra={"timezone": timezone})
        tz = ZoneInfo("UTC")

    local_dt = dt.astimezone(tz)

    # Build format string from settings if not explicitly provided
    if format_str is None:
        # Time format based on setting
        # 24h or 12h
        minutes = "%M:%S" if seconds else "%M"
        time_fmt = (
            f"%H:{minutes}" if display.time_format == "24h" else f"%I:{minutes}%p"
        )

        if include_date or date_only:
            # Date format based on setting
            if display.date_format == "iso":
                date_fmt = "%Y-%m-%d"
            elif display.date_format == "short":
                date_fmt = "%-m/%-d/%Y"  # 11/8/2025
            else:  # long
                date_fmt = "%B %-d, %Y"  # November 8, 2025

            format_str = date_fmt if date_only else f"{date_fmt} {time_fmt}"
        else:
            format_str = time_fmt

    # Format with proper capitalization (Python's strftime uses proper case)
    formatted = local_dt.strftime(format_str)

    # Only lowercase the AM/PM indicator for 12h format
    # Replace " AM" → " am" and " PM" → " pm", but keep month abbreviations capitalized
    if "AM" in formatted:
        formatted = formatted.replace("AM", "am")
    if "PM" in formatted:
        formatted = formatted.replace("PM", "pm")

    return formatted


def humanize_seconds(seconds: int | None) -> str:
    """
    Convert seconds to human-readable duration.

    Examples:
        45 -> "45s"
        90 -> "1m 30s"
        3661 -> "1h 1m"
        86400 -> "1d"
        604800 -> "7d"
    """
    if seconds is None or seconds == 0:
        return "-"

    weeks = seconds // 604800
    days = (seconds % 604800) // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60

    parts = []
    if weeks > 0:
        parts.append(f"{weeks}w")
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if secs > 0 and not (
        weeks or days or hours
    ):  # Only show seconds for short durations
        parts.append(f"{secs}s")

    # Return first 2 parts for brevity (e.g., "1w 2d" or "3h 45m")
    return " ".join(parts[:2]) if parts else "0s"


def humanize_number(value: int | float | None) -> str:
    """
    Convert large numbers to human-readable format (k, m, b).

    Examples:
        1234 -> "1.2k"
        1234567 -> "1.2m"
        1234567890 -> "1.2b"
        999 -> "999"
    """
    if value is None:
        return "-"

    value = float(value)

    if value < 1000:
        return str(int(value))
    elif value < 1_000_000:
        return f"{value / 1000:.1f}k"
    elif value < 1_000_000_000:
        return f"{value / 1_000_000:.1f}m"
    else:
        return f"{value / 1_000_000_000:.1f}b"


def timeago(dt: datetime | None, style: str = "short") -> str:
    """
    Format a datetime as a relative time string.

    Pure Python implementation — no humanize dependency.

    Args:
        dt: A datetime object (assumed UTC)
        style: Output style - 'short' for '5m ago', 'long' for '5 minutes ago',
               'minimal' for '5m' (no suffix)

    Returns:
        Relative time string

    Usage:
        {{ job.last_run_at | timeago }}          -> "5m ago"
        {{ job.last_run_at | timeago('long') }}  -> "5 minutes ago"
        {{ job.last_run_at | timeago('minimal') }} -> "5m"
    """
    if dt is None:
        return "--"

    now = datetime.now(UTC)

    # Ensure timezone-aware
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)

    # Handle future times
    if dt > now:
        return "in the future"

    delta_seconds = int((now - dt).total_seconds())

    if delta_seconds < 1:
        return "just now"

    # Find the largest unit
    short_suffix = "s"
    value = delta_seconds
    for unit_seconds, suffix in _TIME_UNITS:
        if delta_seconds >= unit_seconds:
            value = delta_seconds // unit_seconds
            short_suffix = suffix
            break

    # Long names for 'long' style
    long_names = {
        "w": ("week", "weeks"),
        "d": ("day", "days"),
        "h": ("hour", "hours"),
        "m": ("minute", "minutes"),
        "s": ("second", "seconds"),
    }

    if style == "long":
        singular, plural = long_names[short_suffix]
        unit_name = singular if value == 1 else plural
        return f"{value} {unit_name} ago"
    elif style == "minimal":
        return f"{value}{short_suffix}"
    else:  # short
        return f"{value}{short_suffix} ago"


# The units `timeuntil` rounds to, largest first.
_UNTIL_UNITS = ((604800, "w"), (86400, "d"), (3600, "h"), (60, "min"), (1, "s"))


def timeuntil(dt: datetime | None) -> str:
    """How long from now a planned time is, to the nearest of its largest unit:
    "in 3 h", "in 40 s", and "now" once it has come.

    Usage:
        {{ job.next_run_at | timeuntil }}
    """
    if dt is None:
        return "--"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    seconds = round((dt - datetime.now(UTC)).total_seconds())
    for size, unit in _UNTIL_UNITS:
        # The next unit down, rounded up to a whole one of these, is one of these.
        smaller = next((s for s, _ in _UNTIL_UNITS if s < size), 1)
        if round(seconds / smaller) * smaller >= size:
            return f"in {round(seconds / size)} {unit}"
    return "now"


# What an image built without a commit says its commit is.
_UNSTAMPED = frozenset({"", "dev", "local", "unknown"})


def static_version(commit: str, static_root: Path) -> str:
    """The version in every static URL, so an upgrade loads its own files: the
    `commit` the image was built from, or where none was stamped a digest of the
    files under `static_root`."""
    if commit not in _UNSTAMPED:
        return commit
    digest = hashlib.sha256()
    for path in sorted(p for p in static_root.rglob("*") if p.is_file()):
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{path.relative_to(static_root)} {content}\n".encode())
    return digest.hexdigest()[:12]


# The attribute names the templates write, Alpine's `@click` and htmx's `hx-on::x` among them.
_ATTRIBUTE_NAME = re.compile(r"[A-Za-z_:@][A-Za-z0-9_:.@-]*")


@pass_eval_context
def strict_xmlattr(
    eval_ctx: EvalContext, values: Mapping[str, object], autospace: bool = True
) -> str:
    """Jinja's `xmlattr` for this app's templates, without its two gaps.

    Jinja's skips a missing field silently and writes Markup unescaped. Each value
    here is read with `str`, so a missing field raises under StrictUndefined as it
    does anywhere else in a template, and reaches Jinja's filter as an exact `str`,
    which it escapes. Markup is refused: pass the plain value. None still leaves
    the attribute out.

    Raises:
        ValueError: A key is not an attribute name, or a value is already markup.
    """
    checked: dict[str, str | None] = {}
    for name, value in values.items():
        if not _ATTRIBUTE_NAME.fullmatch(name):
            raise ValueError(f"not an attribute name: {name!r}")
        if hasattr(value, "__html__"):
            raise ValueError(f"attribute {name} takes a plain value, not markup")
        checked[name] = None if value is None else str.__str__(str(value))
    return do_xmlattr(eval_ctx, checked, autospace)


def _shown_target(value: str | None, user: object) -> str | None:
    """`value` as `user` may read it: masked for an editor or admin, cut to its
    scheme, host and port for anyone else, a missing user included."""
    role = None if isinstance(user, Undefined) else getattr(user, "role", None)
    if isinstance(role, str) and role in UserRole._value2member_map_:
        return shown_target(value, UserRole(role))
    return shown_target(value, None)


# The badge variant each status shows as; anything else is neutral.
_NOTIFICATION_STATUS_VARIANTS = {
    "pending": "info",
    "sending": "info",
    "sent": "success",
    "failed": "danger",
    "retrying": "warning",
    "rate_limited": "warning",
    "deduplicated": "info",
    "suppressed": "neutral",
}
_APPROVAL_STATUS_VARIANTS = {
    "pending": "warning",
    "active": "success",
    "paused": "info",
    "disabled": "neutral",
    "archived": "neutral",
    "rejected": "danger",
}


def notification_status_variant(status: object) -> str:
    """The badge variant a notification log row's status shows as."""
    return _NOTIFICATION_STATUS_VARIANTS.get(str(status), "neutral")


def approval_status_variant(status: object) -> str:
    """The badge variant an agent's approval status shows as."""
    return _APPROVAL_STATUS_VARIANTS.get(str(status), "neutral")


def register_filters(jinja_env: Environment) -> None:
    """
    Register all custom filters with a Jinja2 environment.

    Args:
        jinja_env: Jinja2 environment instance
    """
    jinja_env.filters["xmlattr"] = strict_xmlattr
    jinja_env.filters["humanize_seconds"] = humanize_seconds
    jinja_env.filters["format_datetime"] = format_datetime
    jinja_env.filters["humanize_number"] = humanize_number
    jinja_env.filters["timeago"] = timeago
    jinja_env.filters["timeuntil"] = timeuntil
    jinja_env.filters["notification_status_variant"] = notification_status_variant
    jinja_env.filters["approval_status_variant"] = approval_status_variant
    # A check target shown on a page, as the signed-in user's role may read it:
    # `{{ check.target|shown_target(current_user) }}`.
    jinja_env.filters["shown_target"] = _shown_target
    # An agent's stored clock lead as the badge's minutes, and whether it is
    # REFUSING (`app/core/clock_lead.py`): `{{ seconds|clock_minutes }}`.
    jinja_env.filters["clock_minutes"] = shown_minutes
    jinja_env.filters["tags_digest"] = tags_digest
    jinja_env.filters["clock_refusing"] = clock_refusing
    # A percentage to so many places, never rounded up to 100.
    jinja_env.filters["shown_percent"] = shown_percent
    # Whether an agent's results lost to a fast stamp are still shown.
    jinja_env.filters["future_refusal_recent"] = future_refusal_recent

    # Whether an agent holds far more processes than its checks can need
    # (`app/core/agent_processes.py`): `{{ count|processes_far_over }}`.
    jinja_env.filters["processes_far_over"] = far_over
    jinja_env.globals["static_version"] = static_version(
        settings.build_commit, Path(__file__).resolve().parents[1] / "static"
    )
    # paginated_url is universal (every paginated page uses the same URL
    # construction); registering as a global avoids per-template imports.
    jinja_env.globals["paginated_url"] = paginated_url
