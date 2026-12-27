"""Notification log schemas."""

from datetime import datetime
from typing import Any
from uuid import UUID

from app.models.enum_model import CheckType, NotificationStatus
from app.schemas.base_schema import BaseSchema


class NotificationLogEntry(BaseSchema):
    """One notification log with its alert, provider and check.

    The check fields are None when the log's check has since been deleted, and
    for an agent_offline notification, which is about `agent_name`'s agent.
    """

    id: UUID
    sent_at: datetime
    alert_name: str
    alert_id: UUID
    snoozed_until: datetime | None
    provider_name: str
    display_name: str | None
    check_type: CheckType | None
    target: str | None
    status: NotificationStatus
    error_message: str | None
    success: bool | None
    latency_ms: float | None
    check_id: UUID | None
    agent_name: str | None = None
    # What a notification about LuxSwirl itself is about.
    platform_subject: str | None = None
    # What it said (`notification_from_payload`); None on one held back when it
    # was decided, and on a row an older release ended.
    payload: dict[str, Any] | None = None
    # The state its alert was in (`app.core.alert_state`).
    notification_hash: str | None = None


class NotificationNews(BaseSchema):
    """What says which outage a notification is about, and whether anybody was told."""

    id: UUID
    check_id: UUID
    sent_at: datetime
    status: NotificationStatus
    reached: bool | None
    # It says the check is up again.
    recovery: bool
    # The result it was decided on; None for one about missing data.
    check_result_timestamp: datetime | None
