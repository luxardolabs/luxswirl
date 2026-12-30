"""Pydantic schemas for the uptime report: how long checks were up, by what they are."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field

from app.core.query_params import empty_to_none
from app.models.enum_model import UptimeGroupBy
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.base_schema import MAX_TAG_LENGTH, DisplayName
from app.schemas.known_outages_schema import KnownOutages
from app.schemas.paginated_response_schema import PaginatedResponse

# The most checks a group names as its worst.
MAX_WORST = 5


@dataclass
class CheckFigures:
    """How a check did over a time: `uptime` a percentage, None with no result, and
    `downtime` in seconds."""

    uptime: float | None = None
    outages: int = 0
    downtime: float = 0


@dataclass(frozen=True)
class ComparedUptime:
    """How checks did over a time, and over as long before it."""

    since: datetime
    before_since: datetime
    figures: Mapping[UUID, CheckFigures]
    # None where the outages of then are not all known.
    before: Mapping[UUID, CheckFigures] | None
    # What `figures` counts its outages from; None when it is about no check.
    known: KnownOutages | None


def _whole_number(value: object) -> object:
    """A query's `30` as the number a body or a tool sends."""
    return int(value) if isinstance(value, str) and value.isdecimal() else value


class UptimeReportQuery(BaseModel):
    """Which checks a report is about, over how long, and how they are grouped."""

    group_by: UptimeGroupBy = Field(
        UptimeGroupBy.TAG,
        description="One line for each tag of a check, each status page or each check. "
        "A check with two tags counts in both",
    )
    days: Annotated[Literal[7, 30, 90], BeforeValidator(_whole_number)] = 30
    prefix: Annotated[
        Annotated[DisplayName, Field(max_length=255)] | None,
        BeforeValidator(empty_to_none),
    ] = Field(
        None,
        description="Only the tags, pages or checks whose name starts so, whatever its "
        "case: `customer:`",
    )
    tag: Annotated[
        Annotated[DisplayName, Field(max_length=MAX_TAG_LENGTH)] | None,
        BeforeValidator(empty_to_none),
    ] = Field(None, description="Only checks with this tag, however they are grouped")
    page: int = Field(1, ge=1, le=MAX_PAGE)
    per_page: int = Field(50, ge=1, le=200)


class CheckUptimeFigures(BaseModel):
    """How one check did."""

    check_id: UUID
    check_name: str
    uptime_percent: float | None = Field(
        description="Of its results, those that passed; null when it had none"
    )
    outages: int
    downtime_seconds: int


class UptimeGroup(BaseModel):
    """How the checks of a tag or a status page did, or one check."""

    name: str
    id: UUID | None = Field(
        None, description="The status page's or the check's; null for a tag"
    )
    check_count: int
    uptime_percent: float | None = Field(
        description="The mean of its checks', each counted once however often it runs; "
        "null when none had a result"
    )
    outages: int = Field(description="Over all its checks")
    downtime_seconds: int = Field(
        description="The lengths of those outages, added up: two checks down for the "
        "same hour are two hours"
    )
    worst_checks: list[CheckUptimeFigures] = Field(
        description="At most 5 whose uptime was under 100, the lowest first; none when "
        "grouped by check"
    )


class UptimeGroupPage(PaginatedResponse[UptimeGroup]):
    """One page of the report, the lowest uptime first."""


class UptimeReport(BaseModel):
    """Uptime, outages and downtime over the last days."""

    since: datetime
    outages_known_since: datetime = Field(
        description="Since when outages and downtime are counted. It is later than "
        "`since` where the results they are read from are no longer kept, or were too "
        "many; uptime is counted over the whole time all the same"
    )
    groups: UptimeGroupPage
