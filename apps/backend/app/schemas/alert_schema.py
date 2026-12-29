"""
Pydantic schemas for Alert domain.
"""

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import Field, field_validator

from app.core.liveness import MAX_MISSED_INTERVALS
from app.schemas.alert_trigger_type_schema import CheckTriggerType
from app.schemas.base_schema import (
    BaseSchema,
    DisplayName,
    StorableCount,
    StorableJson,
    StorableText,
    TimestampSchema,
)

# The most characters the custom subject's column holds.
MAX_SUBJECT_LENGTH = 500


def _check_missed_intervals(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """A silence trigger's `missed_intervals` is a whole number in range."""
    if config is None or "missed_intervals" not in config:
        return config
    value = config["missed_intervals"]
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 1 <= value <= MAX_MISSED_INTERVALS
    ):
        raise ValueError(
            f"missed_intervals must be a whole number from 1 to {MAX_MISSED_INTERVALS}"
        )
    return config


class AlertBase(BaseSchema):
    """Base schema for Alert with common fields."""

    name: StorableText = Field(
        ..., min_length=1, max_length=255, description="Name of the alert rule"
    )
    description: StorableText | None = Field(None, description="Detailed description")
    trigger_type: CheckTriggerType = Field(
        ...,
        description="Type of trigger (status_change, threshold, repeated_failure, ssl_cert_expiry, no_data, agent_offline)",
    )
    trigger_config: dict[str, Any] = Field(
        ...,
        description="Trigger-specific configuration",
    )
    is_enabled: bool = Field(default=True, description="Whether this alert is active")
    is_global: bool = Field(
        default=False,
        description="Whether this is a global alert (applies to filtered checks)",
    )
    notify_on_recovery: bool = Field(
        default=True,
        description="Send notification when service recovers",
    )
    resend_interval_minutes: int | None = Field(
        default=None,
        ge=1,
        description="Resend notification after X minutes if still down",
    )
    max_resends: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of resends",
    )
    custom_subject: StorableText | None = Field(
        None, max_length=MAX_SUBJECT_LENGTH, description="Custom subject template"
    )
    custom_message: StorableText | None = Field(
        None, description="Custom message body template"
    )

    @field_validator("trigger_config")
    @classmethod
    def _missed_intervals_in_range(cls, value: dict[str, Any]) -> dict[str, Any]:
        _check_missed_intervals(value)
        return value


class AlertCreate(AlertBase):
    """Schema for creating a new alert."""

    # Validated here, not on AlertBase, which also reads stored rows.
    name: DisplayName = Field(
        ..., min_length=1, max_length=255, description="Name of the alert rule"
    )
    trigger_config: StorableJson = Field(
        ..., description="Trigger-specific configuration"
    )
    resend_interval_minutes: StorableCount | None = Field(
        default=None,
        description="Resend notification after X minutes if still down",
    )
    max_resends: StorableCount | None = Field(
        default=None,
        description="Maximum number of resends",
    )

    notification_provider_ids: list[UUID] = Field(
        default_factory=list,
        description="List of notification provider UUIDs to use for this alert",
    )
    check_ids: list[UUID] = Field(
        default_factory=list,
        description="List of check UUIDs to apply this alert to (if not global)",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "Critical Services Down",
                "description": "Alert when critical production services fail",
                "trigger_type": "status_change",
                "trigger_config": {
                    "on_status": ["error"],
                    "consecutive_failures": 3,
                    "check_filters": {
                        "check_types": ["http"],
                        "tags": ["production", "critical"],
                    },
                },
                "is_enabled": True,
                "is_global": True,
                "notify_on_recovery": True,
                "resend_interval_minutes": 30,
                "max_resends": 5,
                "notification_provider_ids": [
                    "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                    "9c858901-8a57-4791-81fe-4c455b099bc9",
                ],
                "check_ids": [],
            }
        }
    }


class AlertUpdate(BaseSchema):
    """Schema for updating an alert."""

    name: DisplayName | None = Field(None, min_length=1, max_length=255)
    description: StorableText | None = None
    trigger_type: CheckTriggerType | None = None
    trigger_config: StorableJson | None = None
    is_enabled: bool | None = None
    is_global: bool | None = None
    notify_on_recovery: bool | None = None
    resend_interval_minutes: StorableCount | None = None
    max_resends: StorableCount | None = None
    custom_subject: StorableText | None = None
    custom_message: StorableText | None = None

    @field_validator("trigger_config")
    @classmethod
    def _missed_intervals_in_range(
        cls, value: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return _check_missed_intervals(value)

    @field_validator("custom_subject")
    @classmethod
    def _subject_fits(cls, value: str | None) -> str | None:
        """v1 of the API published no maximum, and its contract refuses a new one,
        so it is held here."""
        if value is not None and len(value) > MAX_SUBJECT_LENGTH:
            raise ValueError(f"must be at most {MAX_SUBJECT_LENGTH} characters")
        return value

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "Updated Alert Name",
                "is_enabled": False,
                "resend_interval_minutes": 60,
            }
        }
    }


class AlertInDB(AlertBase, TimestampSchema):
    """Schema for alert in database."""

    id: UUID = Field(..., description="Database UUID")
    deleted_at: datetime | None = Field(None, description="Soft delete timestamp")


class AlertResponse(AlertInDB):
    """Schema for alert API responses."""

    notification_provider_count: int | None = Field(
        default=0,
        description="Number of notification providers attached",
    )
    check_count: int | None = Field(
        default=0,
        description="Number of checks this alert applies to",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": 1,
                "name": "Critical Services Down",
                "description": "Alert when critical production services fail",
                "trigger_type": "status_change",
                "trigger_config": {
                    "on_status": ["error"],
                    "consecutive_failures": 3,
                },
                "is_enabled": True,
                "is_global": True,
                "notify_on_recovery": True,
                "resend_interval_minutes": 30,
                "max_resends": 5,
                "custom_subject": None,
                "custom_message": None,
                "notification_provider_count": 2,
                "check_count": 15,
                "created_at": "2024-10-22T10:00:00Z",
                "updated_at": "2024-10-22T10:00:00Z",
                "deleted_at": None,
            }
        }
    }


class AlertOption(BaseSchema):
    """One alert in the check form's assignment list."""

    id: UUID
    name: str
    description: str | None = None
    trigger_type: CheckTriggerType
    is_enabled: bool
    is_global: bool
    notify_on_recovery: bool
    filter_summary: str = Field(
        "", description="What narrows a global alert, in words; empty: nothing does"
    )


@dataclass(frozen=True)
class AlertUrls:
    """Finished hrefs for one alert row (fw.url_assembly_in_view)."""

    edit_form: str
    delete: str
    toggle: str


class AlertRow(AlertResponse):
    """An alert as the settings page lists it: the API shape plus its links."""

    urls: AlertUrls


class AlertNotificationMappingCreate(BaseSchema):
    """Schema for adding a notification provider to an alert."""

    notification_provider_id: UUID = Field(
        ..., description="Notification provider UUID"
    )
    is_enabled: bool = Field(
        default=True, description="Whether this mapping is enabled"
    )


class AlertNotificationMappingUpdate(BaseSchema):
    """Schema for updating an alert-notification mapping."""

    is_enabled: bool


class AlertCheckMappingCreate(BaseSchema):
    """Schema for adding a check to an alert."""

    check_id: UUID = Field(..., description="Check UUID")
    is_enabled: bool = Field(
        default=True, description="Whether this mapping is enabled"
    )
    override_resend_interval: StorableCount | None = Field(
        None,
        description="Override resend interval for this specific check",
    )
    override_max_resends: StorableCount | None = Field(
        None,
        description="Override max resends for this specific check",
    )


class AlertCheckMappingUpdate(BaseSchema):
    """Schema for updating an alert-check mapping."""

    is_enabled: bool | None = None
    override_resend_interval: StorableCount | None = None
    override_max_resends: StorableCount | None = None


class AlertStatsResponse(BaseSchema):
    """Schema for alert statistics."""

    total_alerts: int
    enabled_alerts: int
    global_alerts: int
    total_notifications_sent: int
    notifications_last_24h: int
    failed_notifications_last_24h: int

    model_config = {
        "json_schema_extra": {
            "example": {
                "total_alerts": 10,
                "enabled_alerts": 8,
                "global_alerts": 3,
                "total_notifications_sent": 1234,
                "notifications_last_24h": 45,
                "failed_notifications_last_24h": 2,
            }
        }
    }


@dataclass
class AlertFormData:
    """Parsed alert form data."""

    provider_ids: list[UUID]
    check_ids: list[UUID]


class AlertCheckSnooze(BaseSchema):
    """A snoozed alert-check pair: who, and until when."""

    alert_id: UUID
    alert_name: str
    check_id: UUID
    check_name: str
    snoozed_until: datetime


@dataclass(frozen=True, slots=True)
class SendDecision:
    """Whether to send an alert notification, and to whom.

    `told` holds the providers it goes to and how often each was told of the outage
    before, which its row keeps as `resend_count` (`is_resend` past 0). None for a new
    state, which goes to all of the alert's as their first notice.
    """

    send: bool
    told: Mapping[UUID, int] | None = None

    @property
    def is_resend(self) -> bool:
        """Whether it is a reminder to everyone it goes to."""
        return bool(self.told) and all((self.told or {}).values())

    def among(self, provider_ids: Iterable[UUID]) -> list[UUID]:
        """Those of an alert's providers this is sent through."""
        return [
            provider_id
            for provider_id in provider_ids
            if self.told is None or provider_id in self.told
        ]

    def first_notices(self) -> SendDecision:
        """This without its reminders."""
        if self.told is None:
            return self
        first = {provider: times for provider, times in self.told.items() if not times}
        return SendDecision(send=self.send and bool(first), told=first)


@dataclass(slots=True)
class SilencePassCounts:
    """What one silence-alert pass did: the scheduler job's output."""

    alerts: int = 0
    silent_checks: int = 0
    offline_agents: int = 0
    notified: int = 0
    suppressed: int = 0
    recovered: int = 0
    held: int = 0  # by a maintenance window
    failed: int = 0  # alerts whose evaluation raised, rolled back and skipped

    def as_dict(self) -> dict[str, int]:
        return asdict(self)
