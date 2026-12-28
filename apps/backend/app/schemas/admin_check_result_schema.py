"""
Pydantic schemas for a check's results on the admin API.

A result is read in three shapes: a page of raw results, one result whole
(with its artifacts' metadata), and the time-bucketed
series and summary the check detail panel draws.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, Field, WithJsonSchema

from app.models.enum_model import CheckErrorType, CheckFailureKind
from app.schemas.check_artifact_schema import CheckArtifactResponse
from app.schemas.paginated_response_schema import PaginatedResponse

# The kind a failed result carries. The vocabulary grows as the agent learns to
# name more failures, so a client reads one it does not know as a failure of no
# known kind.
ShownErrorKind = Annotated[
    CheckFailureKind | None,
    WithJsonSchema(
        {
            "anyOf": [
                {
                    "type": "string",
                    "x-extensible-enum": [kind.value for kind in CheckFailureKind],
                },
                {"type": "null"},
            ],
            "description": (
                "What kind of failure it is, as the agent named it: the one to read. "
                "The set of kinds grows. Null when the agent named none (a browser "
                "check's script failed, or the agent is an older one): `error` says "
                "what there is"
            ),
        }
    ),
]
# Its category, which every release takes: kept so an older server or client goes on.
ShownErrorType = Annotated[
    CheckErrorType | None,
    Field(
        description="One of six broad categories, kept for older releases. Read "
        "`error_kind`: this one can say `unknown_error` where the kind is known, or "
        "`timeout_error` for an answer that came and was slow"
    ),
]


class AdminCheckResult(BaseModel):
    """One execution of a check, as the agent reported it."""

    id: UUID
    check_id: UUID
    agent_id: UUID
    timestamp: datetime
    success: bool
    latency_ms: float | None = None
    error: str | None = None
    error_type: ShownErrorType = None
    error_kind: ShownErrorKind = None
    http_status_code: int | None = None
    http_response_time_ms: float | None = None
    metrics: dict[str, Any] | None = Field(
        None,
        description="The check type's own measurements (DNS records, row counts, ...)",
    )


class AdminResultArtifact(CheckArtifactResponse):
    """A screenshot or trace of one result, and where its bytes are read."""

    content_path: str | None = Field(
        None,
        description="Where this API serves the artifact itself, to an editor or "
        "admin; null for a viewer",
    )


class AdminCheckResultDetail(AdminCheckResult):
    """One result whole, with its artifacts."""

    response_data: str | None = Field(
        None,
        description="The first 4 KB of the answer, for a failed result of a check whose "
        "`keep_failed_answer` was on, or the end of what a heartbeat's job sent as it "
        "failed; null for any other, and always for a viewer",
    )
    artifacts: list[AdminResultArtifact] = Field(
        default_factory=list,
        description="What the browser recorded in a synthetic run, for as long as it is "
        "kept: a failed run's, and of the runs that passed the check's newest one's. "
        "Always empty for a viewer",
    )


class CheckResultPage(PaginatedResponse[AdminCheckResult]):
    """One page of a check's results, newest first."""


class CheckHistoryPoint(BaseModel):
    """One time bucket: whether every result in it passed, their mean latency."""

    bucket_time: datetime
    success: bool | None = None
    latency_ms: float | None = None
    error: str | None = None


class CheckHistory(BaseModel):
    """A check's results since a moment, in time buckets (at most 500)."""

    check_id: UUID
    hours: int = Field(description="The window's length, rounded up to whole hours")
    since: datetime = Field(description="Where the window starts")
    bucket_seconds: int = Field(description="How long one point covers")
    points: list[CheckHistoryPoint]


class CheckSummary(BaseModel):
    """A check's results since a moment, counted, and its latest result."""

    check_id: UUID
    hours: int = Field(description="The window's length, rounded up to whole hours")
    since: datetime = Field(description="Where the window starts")
    total: int
    successful: int
    uptime_percent: float | None = Field(
        None, description="successful / total x 100; null with no results"
    )
    avg_latency_ms: float | None = None
    min_latency_ms: float | None = None
    max_latency_ms: float | None = None
    latest: AdminCheckResult | None = None
