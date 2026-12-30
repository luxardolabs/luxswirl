"""
Platform alert schemas - alerts about LuxSwirl itself, which cover no check.
"""

from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enum_model import PlatformProblemKind
from app.schemas.admin_alert_schema import MAX_PROVIDERS
from app.schemas.alert_schema import MAX_SUBJECT_LENGTH
from app.schemas.base_schema import DisplayName, StorableCount, StorableText

_CONDITIONS = (
    "What it tells of: agent_near_limit (processes, open files, memory), "
    "agent_losing_results (reports refused for good, or stamped ahead of time), "
    "agent_backlog (results that stay on its disk), provider_failing (told through the "
    "alert's other providers), job_failing (a scheduler job, or "
    "TimescaleDB's own that delete and compress old results), alerting_stuck (results "
    "nobody judges, notifications nobody sends)"
)


class PlatformAlertCreate(BaseModel):
    """A new alert about LuxSwirl itself."""

    model_config = ConfigDict(extra="forbid")

    name: DisplayName = Field(..., min_length=1, max_length=255)
    description: StorableText | None = None
    conditions: list[PlatformProblemKind] = Field(
        default_factory=lambda: list(PlatformProblemKind),
        min_length=1,
        max_length=len(PlatformProblemKind),
        description=f"{_CONDITIONS}. All of them when left out",
    )
    is_enabled: bool = True
    notify_on_recovery: bool = Field(True, description="Tell when a problem is over")
    resend_interval_minutes: StorableCount | None = Field(
        None, description="Remind this often while a problem goes on"
    )
    max_resends: StorableCount | None = Field(
        None, description="The most reminders of one problem; null: no limit"
    )
    custom_subject: StorableText | None = Field(None, max_length=MAX_SUBJECT_LENGTH)
    custom_message: StorableText | None = None
    notification_provider_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_PROVIDERS,
        description="Who it tells; with none, nobody",
    )


# A change may set these, never clear them.
_REQUIRED = (
    "name",
    "conditions",
    "is_enabled",
    "notify_on_recovery",
    "notification_provider_ids",
)


class PlatformAlertUpdate(BaseModel):
    """A change: the fields sent; one left out is unchanged, one sent as null is
    cleared, and a list is replaced whole."""

    model_config = ConfigDict(extra="forbid")

    name: DisplayName | None = Field(None, min_length=1, max_length=255)
    description: StorableText | None = None
    conditions: list[PlatformProblemKind] | None = Field(
        None,
        min_length=1,
        max_length=len(PlatformProblemKind),
        description=_CONDITIONS,
    )
    is_enabled: bool | None = None
    notify_on_recovery: bool | None = None
    resend_interval_minutes: StorableCount | None = None
    max_resends: StorableCount | None = None
    custom_subject: StorableText | None = Field(None, max_length=MAX_SUBJECT_LENGTH)
    custom_message: StorableText | None = None
    notification_provider_ids: list[UUID] | None = Field(None, max_length=MAX_PROVIDERS)

    @model_validator(mode="after")
    def _none_cleared(self) -> Self:
        cleared = [
            name
            for name in _REQUIRED
            if name in self.model_fields_set and getattr(self, name) is None
        ]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self


class PlatformAlertResponse(BaseModel):
    """An alert about LuxSwirl itself."""

    id: UUID
    name: str
    description: str | None = None
    conditions: list[PlatformProblemKind]
    is_enabled: bool
    notify_on_recovery: bool
    resend_interval_minutes: int | None = None
    max_resends: int | None = None
    custom_subject: str | None = None
    custom_message: str | None = None
    notification_provider_ids: list[UUID] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class PlatformAlertList(BaseModel):
    """Every platform alert."""

    items: list[PlatformAlertResponse]
