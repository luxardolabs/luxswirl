"""The fields the Alerting page's forms post."""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Form

from app.models.enum_model import PlatformProblemKind, StarterAlert


@dataclass(kw_only=True)
class PlatformAlertFields:
    """An alert about LuxSwirl itself, made or changed. A box left unticked is not
    posted."""

    name: Annotated[str, Form()]
    conditions: Annotated[list[PlatformProblemKind] | None, Form()] = None
    provider_ids: Annotated[list[UUID] | None, Form()] = None
    resend_interval_minutes: Annotated[int | None, Form()] = None
    notify_on_recovery: Annotated[bool, Form()] = False
    is_enabled: Annotated[bool, Form()] = False


@dataclass(kw_only=True)
class StarterAlertFields:
    """Which of the missing alerts to make, and who they tell."""

    alerts: Annotated[list[StarterAlert] | None, Form()] = None
    provider_ids: Annotated[list[UUID] | None, Form()] = None


@dataclass(kw_only=True)
class OutsideWatchFields:
    """The outside address. One left blank stays as it is: it is never shown."""

    interval_minutes: Annotated[int, Form()]
    url: Annotated[str, Form()] = ""
    is_enabled: Annotated[bool, Form()] = False
