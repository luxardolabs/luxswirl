"""
Heartbeat schemas - a check whose job calls the server, as people make and read it.
"""

from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enum_model import CheckHealthStatus
from app.schemas.base_schema import CheckTagList, DisplayName, StorableText
from app.schemas.paginated_response_schema import PaginatedResponse

MIN_PERIOD_SECONDS = 60
# 31 days: a job that runs monthly.
MAX_PERIOD_SECONDS = 31 * 86_400
MIN_GRACE_SECONDS = 60
MAX_GRACE_SECONDS = 7 * 86_400
DEFAULT_GRACE_SECONDS = 3_600

_REQUIRED = ("display_name", "period_seconds", "grace_seconds", "enabled")


class HeartbeatCreate(BaseModel):
    """A new heartbeat."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    display_name: DisplayName = Field(
        ..., min_length=1, max_length=255, description="What the job is"
    )
    period_seconds: int = Field(
        ...,
        ge=MIN_PERIOD_SECONDS,
        le=MAX_PERIOD_SECONDS,
        description="How often the job runs, in seconds: 86400 for a nightly one",
    )
    grace_seconds: int = Field(
        DEFAULT_GRACE_SECONDS,
        ge=MIN_GRACE_SECONDS,
        le=MAX_GRACE_SECONDS,
        description="How late its call may be, in seconds, before the check is down: "
        "more than the time the job takes varies by",
    )
    description: StorableText | None = Field(None, max_length=1000)
    tags: CheckTagList | None = None
    enabled: bool = True
    depends_on_check_id: UUID | None = Field(
        None,
        description="Id of the check the job's host, or what the job needs, is watched "
        "by: a call missed while it, or a check above it, was down tells nobody. What "
        "the job itself reports as failed is told all the same",
    )


class HeartbeatUpdate(BaseModel):
    """What to change of a heartbeat: only the fields sent."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    display_name: DisplayName | None = Field(None, min_length=1, max_length=255)
    period_seconds: int | None = Field(
        None, ge=MIN_PERIOD_SECONDS, le=MAX_PERIOD_SECONDS
    )
    grace_seconds: int | None = Field(None, ge=MIN_GRACE_SECONDS, le=MAX_GRACE_SECONDS)
    description: StorableText | None = Field(None, max_length=1000)
    tags: CheckTagList | None = None
    enabled: bool | None = None
    depends_on_check_id: UUID | None = Field(
        None, description="As in a new heartbeat; null for none"
    )

    @model_validator(mode="after")
    def _required_not_cleared(self) -> Self:
        cleared = [
            field
            for field in _REQUIRED
            if field in self.model_fields_set and getattr(self, field) is None
        ]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self


class HeartbeatResponse(BaseModel):
    """A heartbeat and how it stands."""

    id: UUID = Field(
        ...,
        description="The check's id: its results, history, summary, "
        "alerts and status page items are read and set by it",
    )
    display_name: str
    description: str | None
    period_seconds: int
    grace_seconds: int
    tags: list[str]
    enabled: bool
    depends_on_check_id: UUID | None = Field(
        None, description="The check it depends on; null for none"
    )
    ping_path: str | None = Field(
        None,
        description="Where on this server the job sends a POST when it ends well, and "
        "`/fail` after it when it does not. It is a credential: null for a viewer",
    )
    last_call_at: datetime | None = Field(None, description="When the job last called")
    last_output: str | None = Field(
        None,
        description="The end of what the job sent as it last failed, in its own words, "
        "while it is down for that. Null for a viewer",
    )
    due_at: datetime = Field(
        ..., description="When the next call is missed, its grace included"
    )
    latest_status: CheckHealthStatus
    success_rate_24h: float | None = None
    created_at: datetime
    updated_at: datetime


class HeartbeatPage(PaginatedResponse[HeartbeatResponse]):
    """One page of heartbeats."""
