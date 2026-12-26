"""
Pydantic schemas for notification providers and notification logs on the
admin API.

A provider's config holds its credentials (an SMTP password, a webhook URL
whose path can itself be the credential, request headers), so a viewer's
token reads every provider with `config` null, and an editor's reads it with
every secret hidden: an answer can end in a script's log or an AI client's
transcript. A hidden value sent back in a change keeps the stored one.
"""

from datetime import datetime
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enum_model import (
    NotificationProviderType,
    NotificationStatus,
    ShownStatus,
)
from app.schemas.check_type_schema import AgentCheckTypeOrNone
from app.schemas.notification_provider_schema import (
    NotificationProviderCreate,
    NotificationProviderUpdate,
)
from app.schemas.paginated_response_schema import PaginatedResponse


class AdminProvider(BaseModel):
    """A notification provider; `config` is null for a viewer."""

    id: UUID
    provider_type: NotificationProviderType
    friendly_name: str
    is_enabled: bool
    is_default_enabled: bool
    rate_limit_count: int | None = None
    rate_limit_window_minutes: int | None = None
    config: dict[str, Any] | None = Field(
        None,
        description="The provider's settings, editors only; `***` stands for a "
        "secret, and sent back in a change keeps the stored one",
    )
    created_at: datetime
    updated_at: datetime


class ProviderPage(PaginatedResponse[AdminProvider]):
    """One page of notification providers."""


class ProviderTypeInfo(BaseModel):
    """A provider type and the config fields it takes."""

    type: NotificationProviderType
    name: str
    description: str
    config_schema: dict[str, Any]
    example_payload: dict[str, Any] | None = Field(
        None, description="The JSON it posts for a check that went down; null for email"
    )


class AdminProviderCreate(NotificationProviderCreate):
    """A new provider: its type, name and config, validated by the type."""

    model_config = ConfigDict(extra="forbid")


# What a change may clear with null: a provider's rate limit.
_CLEARABLE = frozenset({"rate_limit_count", "rate_limit_window_minutes"})


class AdminProviderUpdate(NotificationProviderUpdate):
    """A change to a provider: the fields sent; a config is replaced whole."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _none_cleared(self) -> Self:
        cleared = [
            f for f in self.model_fields_set - _CLEARABLE if getattr(self, f) is None
        ]
        if cleared:
            raise ValueError(
                f"These fields cannot be null: {', '.join(sorted(cleared))}"
            )
        return self


class ProviderTestResult(BaseModel):
    """Whether a test notification went through, and why not."""

    success: bool
    error: str | None = None


class NotificationMessage(BaseModel):
    """What a notification said, or was to say. Each kind of provider lays it out its
    own way."""

    headline: str = Field(description="The check, its status and why, in one line")
    status: ShownStatus
    is_recovery: bool
    target: str = Field(description="Its scheme, host and port alone")
    agent_name: str | None = None
    timestamp: str | None = Field(None, description="When the check ran")
    latency_ms: float | None = None
    http_status_code: int | None = None
    error: str | None = Field(None, description="Each URL in it cut to its host")
    detail: str | None = Field(None, description="A certificate alert's finding")
    custom_subject: str | None = Field(None, description="The alert's own subject")
    custom_message: str | None = Field(None, description="The alert's own text")
    job_output: str | None = Field(
        None,
        description="The end of what a heartbeat's job sent as it failed, in its own "
        "words. Null for a viewer",
    )


class AdminNotificationLog(BaseModel):
    """One notification attempt: which alert, provider and check, and its outcome."""

    id: UUID
    sent_at: datetime
    status: NotificationStatus
    error_message: str | None = Field(
        None, description="Why it was not sent; URLs cut to their host"
    )
    alert_id: UUID
    alert_name: str
    provider_name: str
    check_id: UUID | None = None
    check_name: str | None = None
    # None for a heartbeat too, whose type v1 does not know.
    check_type: AgentCheckTypeOrNone = None
    check_target: str | None = Field(None, description="Credentials masked")
    snoozed_until: datetime | None = None
    message: NotificationMessage | None = Field(
        None,
        description="What it said, or was to say; null on one whose delivery ended "
        "before the server kept messages",
    )


class NotificationLogPage(PaginatedResponse[AdminNotificationLog]):
    """One page of notification attempts, newest first."""
