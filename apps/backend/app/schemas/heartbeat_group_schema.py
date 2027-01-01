"""
Heartbeat group schemas - one key for a group of jobs, as people make and read it.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.models.enum_model import CheckHealthStatus
from app.schemas.base_schema import DisplayName, StorableText
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.schemas.paginated_response_schema import PaginatedResponse

DEFAULT_MAX_HEARTBEATS = 100
MOST_HEARTBEATS = 1_000

# The two kinds of schedule a call may name, each the query parameter that holds its line,
# and the zone it is read in.
_SCHEDULES = ("cron", "on_calendar")
_ZONE = "time_zone"
_WHEN = ("period_seconds", *_SCHEDULES, _ZONE)
# What the call that makes a heartbeat may say of it, by query parameters. Nothing that
# reaches past the heartbeat itself (a check it depends on), and not whether it is on: a
# key that leaked would make what nobody hears of. Its tags are some of the group's: a tag
# puts a check on the status pages that show it, a public one too.
SAID_BY_A_CALL = (*_WHEN, "grace_seconds", "max_run_seconds", "tags")

_REQUIRED = ("name", "defaults", "max_heartbeats")


class HeartbeatGroupDefaults(HeartbeatCreate):
    """What a heartbeat made by the group's key starts out as: the settings of a new
    heartbeat, all but its name, which is in the call."""

    display_name: SkipJsonSchema[DisplayName] = Field("job", exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _names_nothing(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "display_name" in data:
            raise ValueError("A group's defaults hold no name: each call gives one")
        return data

    @classmethod
    def stored(cls, defaults: Mapping[str, Any]) -> Self:
        """The defaults as a row holds them, without a setting this release does not
        know."""
        known = cls.model_fields.keys() - {"display_name"}
        return cls(**{name: defaults[name] for name in defaults if name in known})

    def named(self, name: str, said: Mapping[str, str]) -> HeartbeatCreate:
        """The heartbeat a call of `name` makes, with what the call `said` of it.

        Raises:
            ValueError: The name or a setting is not what a heartbeat takes.
        """
        settings: dict[str, Any] = self.model_dump(exclude_none=True)
        settings.update(self._when(said))
        for field, value in said.items():
            if field == "tags":
                settings[field] = self._some_tags(value)
            elif field not in _WHEN:
                settings[field] = value
        return HeartbeatCreate(**{**settings, "display_name": name})

    def _some_tags(self, said: str) -> list[str]:
        """Those of the group's own tags that the call names."""
        tags = [tag.strip() for tag in said.split(",") if tag.strip()]
        if not set(tags) <= set(self.tags or ()):
            raise ValueError("A call can name only tags that the group's defaults have")
        return tags

    def _when(self, said: Mapping[str, str]) -> dict[str, Any]:
        """When its job runs. How often and at which times are one setting: what the call
        says of it takes the place of the group's, whichever of the two that is. A time
        zone alone moves the group's own schedule to the clock of the job's machine."""
        kinds = [kind for kind in _SCHEDULES if kind in said]
        if len(kinds) + ("period_seconds" in said) > 1:
            raise ValueError(f"Say one of period_seconds, {' and '.join(_SCHEDULES)}")
        zone = said.get(_ZONE) or (self.schedule.time_zone if self.schedule else "UTC")
        if kinds:
            line = {"type": kinds[0], "lines": [said[kinds[0]]], _ZONE: zone}
            return {"period_seconds": None, "schedule": line}
        if "period_seconds" in said:
            return {"period_seconds": said["period_seconds"], "schedule": None}
        if self.schedule is None:
            if _ZONE in said:
                raise ValueError(f"A {_ZONE} needs a schedule: say cron or on_calendar")
            return {}
        return {"schedule": {**self.schedule.model_dump(), _ZONE: zone}}


class HeartbeatGroupCreate(BaseModel):
    """A new group."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: DisplayName = Field(
        ..., min_length=1, max_length=100, description="What its jobs are"
    )
    description: StorableText | None = Field(None, max_length=1000)
    defaults: HeartbeatGroupDefaults = Field(
        ...,
        description="The settings of a heartbeat the key makes. A change of them "
        "changes none that is made already",
    )
    max_heartbeats: int = Field(
        DEFAULT_MAX_HEARTBEATS,
        ge=1,
        le=MOST_HEARTBEATS,
        description="How many heartbeats the group holds at most: whoever has the key "
        "can fill it",
    )


class HeartbeatGroupUpdate(BaseModel):
    """What to change of a group: only the fields sent. `defaults` is replaced whole."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: DisplayName | None = Field(None, min_length=1, max_length=100)
    description: StorableText | None = Field(None, max_length=1000)
    defaults: HeartbeatGroupDefaults | None = None
    max_heartbeats: int | None = Field(None, ge=1, le=MOST_HEARTBEATS)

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


class HeartbeatGroupMemberResponse(BaseModel):
    """One heartbeat of a group."""

    check_id: UUID = Field(..., description="The heartbeat's id")
    called_as: str = Field(
        ...,
        description="Its name in the address its job calls, which stays when the "
        "heartbeat is renamed",
    )
    display_name: str
    enabled: bool
    latest_status: CheckHealthStatus
    late: bool = Field(
        False,
        description="Whether, up so far, its call is due and still within its grace",
    )
    last_call_at: datetime | None = Field(
        ..., description="When the job last said that a run ended, well or not"
    )
    made_at: datetime = Field(..., description="When its first call made it")
    made_from: str | None = Field(
        None, description="The address that call came from. Null for a viewer"
    )


class HeartbeatGroupSummary(BaseModel):
    """A group, without its heartbeats."""

    id: UUID
    name: str
    description: str | None
    defaults: HeartbeatGroupDefaults
    parent_deleted: bool = Field(
        False,
        description="Whether the check that a new heartbeat was to depend on was "
        "deleted since: it depends on none until `defaults` names another",
    )
    max_heartbeats: int
    heartbeat_count: int
    has_key: bool = Field(
        ..., description="False once it was revoked, until it is given a new one"
    )
    key_set_at: datetime = Field(
        ..., description="When the key was last made, replaced or revoked"
    )
    ping_path: str | None = Field(
        None,
        description="Where on this server the group's jobs send a POST: "
        "`<ping_path>/<name>`, and `/start`, `/fail`, `/log` or `/<exit status>` after "
        "it. It is a credential: null for a viewer, and while the group has no key",
    )
    created_at: datetime
    updated_at: datetime


class HeartbeatGroupResponse(HeartbeatGroupSummary):
    """A group and every heartbeat its key made."""

    heartbeats: list[HeartbeatGroupMemberResponse]


class HeartbeatGroupPage(PaginatedResponse[HeartbeatGroupSummary]):
    """One page of groups."""


class GroupPingAnswer(BaseModel):
    """The call of a group's job was taken."""

    received: bool = Field(True, description="The call was recorded")
    created: bool = Field(..., description="Whether this call made the heartbeat")
