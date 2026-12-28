"""Typed query-parameter filters — the one standard for enum-ish filters.

A closed-set filter (status / type / …) is typed as its **enum**, so FastAPI
validates it at the boundary (a bad value is a 422, the allowed values land in
OpenAPI) and nothing downstream ever sees a loose string. "No filter" is the
absence of the param or an empty string (the dropdown's "All" option), which a
single ``BeforeValidator`` normalizes to ``None`` before enum validation.

The enum is the single source of truth: add a member and the write-validator,
the dropdown, and the filter here all pick it up. Reference filters (an id, not
a closed set) are typed ``UUID | None`` so a malformed id is a 422 at the edge
instead of a 500 from a downstream ``::uuid`` cast.

A router then declares e.g. ``status: JobStatusFilter = None`` and does nothing
else — the value arrives already validated and normalized. The ``empty_to_none``
validator is exported for the rare param that also needs a custom ``alias=``.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Query
from pydantic import AfterValidator, BeforeValidator, Field, StringConstraints

from app.core.history_window import MAX_POINTS, MIN_POINTS
from app.core.storable_text import storable_text
from app.models.enum_model import (
    AuditOutcome,
    AuditSurface,
    CheckHealthStatus,
    CheckType,
    JobStatus,
    JobType,
    MaintenanceWindowState,
    NotificationProviderType,
    NotificationStatus,
    SettingCategory,
    UserRole,
)
from app.schemas.base_schema import MAX_TAG_LENGTH, MAX_TAGS, refuse_search_controls


def empty_to_none(v: object) -> object:
    """Normalize the dropdown's "All" option ('') to None before enum validation."""
    return None if isinstance(v, str) and v.strip() == "" else v


def one_line_or_none(v: str | None) -> str | None:
    """A text filter as given, refused (422) when it holds a control character
    (`refuse_search_controls`).

    A filter is matched against one-line text (names, tags), so no control
    character can usefully match, and a NUL is a character PostgreSQL refuses
    outright. A zero-width joiner, a ZWNJ or a soft hyphen is kept: a stored
    name can hold one.
    """
    return None if v is None else refuse_search_controls(v)


def split_csv(value: str | None) -> list[str] | None:
    """Split a comma-separated filter value into a clean list (empty -> None).

    Used for multi-value filters whose wire form is a CSV string (e.g. ``?tags=a,b``).
    """
    if not value:
        return None
    items = [v.strip() for v in value.split(",") if v.strip()]
    return items or None


def _storable_key(key: str) -> str:
    if not storable_text(key):
        raise ValueError("no key holds this text")
    return key


# A row's text key in a path (a setting's, a scheduled job's): one no column can
# hold (`%00`) is refused at the edge, never a database error.
RowKey = Annotated[str, AfterValidator(_storable_key)]

# ── Closed-set filters: typed by the enum (single source of truth) ──────────
JobStatusFilter = Annotated[
    JobStatus | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by job status"),
]
JobTypeFilter = Annotated[
    JobType | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by job type"),
]
SettingCategoryFilter = Annotated[
    SettingCategory | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by setting category"),
]
ExpectedCount = Annotated[
    Annotated[int, Field(ge=1)] | None,
    BeforeValidator(empty_to_none),
    Query(description="How many the page showed"),
]
CheckTypeFilter = Annotated[
    CheckType | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by check type"),
]
HealthStatusFilter = Annotated[
    CheckHealthStatus | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by health (up/down/unknown)"),
]
NotifStatusFilter = Annotated[
    NotificationStatus | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by notification status"),
]
ProviderTypeFilter = Annotated[
    NotificationProviderType | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by provider type"),
]

# ── Reference filters: a specific instance id (UUID), not a closed set ──────
ProviderIdFilter = Annotated[
    UUID | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by provider id"),
]
AlertIdFilter = Annotated[
    UUID | None, BeforeValidator(empty_to_none), Query(description="Filter by alert id")
]
AgentIdFilter = Annotated[
    UUID | None, BeforeValidator(empty_to_none), Query(description="Filter by agent id")
]
TestedCheckFilter = Annotated[
    UUID | None,
    BeforeValidator(empty_to_none),
    Query(description="Send this check's latest result, not made-up news"),
]
UserIdFilter = Annotated[
    UUID | None, BeforeValidator(empty_to_none), Query(description="Filter by user id")
]
ApiTokenIdFilter = Annotated[
    UUID | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by API token id"),
]
AuditSurfaceFilter = Annotated[
    AuditSurface | None,
    BeforeValidator(empty_to_none),
    Query(description="Which token surface: mcp or api"),
]
AuditOutcomeFilter = Annotated[
    AuditOutcome | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by outcome: success, error or denied"),
]

# ── Scalar filters: optional non-str params a dropdown/form can submit as '' ──
# The same empty→None normalization the enum filters get — an optional int/bool
# query param 422s on the "All" option's '' without it (fw.optional_query_empty_safe).
MaintenanceStateFilter = Annotated[
    MaintenanceWindowState | None,
    BeforeValidator(empty_to_none),
    Query(description="Only windows that are open, to come (upcoming) or over"),
]
PerPageFilter = Annotated[
    int | None,
    BeforeValidator(empty_to_none),
    Query(ge=10, le=200, description="Items per page (defaults to setting)"),
]
HistoryHoursFilter = Annotated[
    int | None,
    BeforeValidator(empty_to_none),
    Query(ge=1, le=168, description="Hours of history to show (defaults to setting)"),
]
RunFilter = Annotated[
    UUID | None,
    BeforeValidator(empty_to_none),
    Query(description="The run to show, one of the check's results; the newest"),
]
MaxPointsFilter = Annotated[
    int | None,
    BeforeValidator(empty_to_none),
    Query(
        ge=MIN_POINTS,
        le=MAX_POINTS,
        description="At most this many points: the time buckets widen to fit",
    ),
]
TimeRangeFilter = Annotated[
    int | None,
    BeforeValidator(empty_to_none),
    Query(description="Status bar time range in minutes"),
]
EnabledFilter = Annotated[
    bool | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by enabled status"),
]
GlobalFilter = Annotated[
    bool | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by global status"),
]
PublicFilter = Annotated[
    bool | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by public status"),
]
UserRoleFilter = Annotated[
    UserRole | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by role"),
]
ActiveFilter = Annotated[
    bool | None,
    BeforeValidator(empty_to_none),
    Query(description="Filter by active status"),
]
SuccessFilter = Annotated[
    bool | None,
    BeforeValidator(empty_to_none),
    Query(description="Failed results alone (false), or passed ones (true)"),
]
SinceFilter = Annotated[
    datetime | None,
    BeforeValidator(empty_to_none),
    Query(description="From this time (ISO 8601; no zone is UTC)"),
]
UntilFilter = Annotated[
    datetime | None,
    BeforeValidator(empty_to_none),
    Query(description="Up to this time (ISO 8601; no zone is UTC)"),
]

# ── Text filters: one line of free text, bounded as the values they match ──
# An empty one is no filter, as the form's blank field means. The bound sits on the
# text itself, not on the optional value: a blank field is None by then, and a
# length constraint on None is a TypeError (500), not a 422.
SearchFilter = Annotated[
    Annotated[str, StringConstraints(max_length=255)] | None,
    BeforeValidator(empty_to_none),
    AfterValidator(one_line_or_none),
    Query(description="Search text"),
]
TagFilter = Annotated[
    Annotated[str, StringConstraints(max_length=MAX_TAG_LENGTH)] | None,
    BeforeValidator(empty_to_none),
    AfterValidator(one_line_or_none),
    Query(description="Filter by tag"),
]
TagsFilter = Annotated[
    Annotated[str, StringConstraints(max_length=MAX_TAGS * (MAX_TAG_LENGTH + 1))]
    | None,
    BeforeValidator(empty_to_none),
    AfterValidator(one_line_or_none),
    Query(description="Filter by tags, comma-separated"),
]
