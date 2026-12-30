"""
Pydantic schemas for StatusPage domain.
"""

import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, NamedTuple, get_args
from uuid import UUID

from pydantic import AfterValidator, Field, field_validator

from app.models.enum_model import CheckHealthStatus
from app.schemas.base_schema import (
    BaseSchema,
    NoteText,
    PlainText,
    StorableJson,
    StorableText,
    TimestampSchema,
)
from app.schemas.check_schema import DashboardCheck

# The status-bar windows a page may show, in minutes.
StatusBarMinutes = Literal[30, 60, 120, 240, 480, 1440]
ALLOWED_TIME_RANGES: list[int] = list(get_args(StatusBarMinutes))


def _url_slug(value: str) -> str:
    """Refuse a slug that is no plain URL path segment: ASCII letters, digits,
    hyphens and underscores, as the admin API takes it."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value) or not value.strip("-_"):
        raise ValueError(
            "Slug must contain only the letters a-z, digits, hyphens, and underscores"
        )
    return value.lower()


PageSlug = Annotated[
    StorableText, Field(min_length=1, max_length=255), AfterValidator(_url_slug)
]
"""A slug as a write sets it, stored in lower case. A stored page is read as it is."""


class StatusPageBase(BaseSchema):
    """Base schema for StatusPage with common fields."""

    name: StorableText = Field(
        ..., min_length=1, max_length=255, description="Display name of the status page"
    )
    slug: StorableText = Field(
        ...,
        min_length=1,
        max_length=255,
        description="URL-friendly slug (e.g., /status/production)",
    )
    description: StorableText | None = Field(
        None, max_length=1000, description="Optional description"
    )
    is_public: bool = Field(
        True, description="Whether the status page is publicly accessible"
    )

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        """Validate slug is URL-safe."""
        if not v.replace("-", "").replace("_", "").isalnum():
            raise ValueError(
                "Slug must contain only alphanumeric characters, hyphens, and underscores"
            )
        return v.lower()


class StatusPageCreate(StatusPageBase):
    """Schema for creating a new status page."""

    name: PlainText = Field(..., min_length=1, max_length=255)
    slug: PageSlug
    description: NoteText | None = Field(None, max_length=1000)
    config: StorableJson | None = Field(
        None, description="Display configuration (theme, show_uptime, etc.)"
    )
    items: list[StorableJson] = Field(
        default_factory=list,
        description="Ordered array of items to display (checks and groups)",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "Production Status",
                "slug": "production",
                "description": "Status page for all production services",
                "is_public": True,
                "config": {
                    "theme": "dark",
                    "show_uptime": True,
                    "refresh_interval": 10,
                },
                "items": [
                    {
                        "type": "check",
                        "check_id": "550e8400-e29b-41d4-a716-446655440000",
                        "order": 0,
                    },
                    {
                        "type": "group",
                        "name": "API Services",
                        "order": 1,
                        "filter": {"tags": ["api", "production"]},
                        "collapsed": False,
                    },
                ],
            }
        }
    }


class StatusPageUpdate(BaseSchema):
    """Schema for updating a status page."""

    name: PlainText | None = Field(None, min_length=1, max_length=255)
    slug: PageSlug | None = None
    description: NoteText | None = Field(None, max_length=1000)
    is_public: bool | None = None
    config: StorableJson | None = None
    items: list[StorableJson] | None = None

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "Production Status (Updated)",
                "description": "Updated description",
                "is_public": False,
            }
        }
    }


class StatusPageInDB(StatusPageBase, TimestampSchema):
    """Schema for status page in database."""

    id: UUID = Field(..., description="Status Page UUID")
    config: dict[str, Any] | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)

    # Derived from `items`, which this schema already carries — no extra query,
    # and no relationship to lazy-load. The list page reads both; they were ORM
    # properties, so the seam conversion left the template calling for something
    # the schema did not have and /status-pages raised UndefinedError.
    @property
    def check_count(self) -> int:
        """Count of direct check items (not including checks inside groups)."""
        return sum(1 for item in self.items if item.get("type") == "check")

    @property
    def group_count(self) -> int:
        """Count of group items."""
        return sum(1 for item in self.items if item.get("type") == "group")


@dataclass(frozen=True)
class StatusPageUrls:
    """Finished hrefs for one status page. Built by route NAME so a router path
    change propagates on its own (fw.url_assembly_in_view)."""

    edit_form: str
    manage: str
    delete: str
    update: str
    available_checks: str
    public: str
    reorder: str
    add_check: str
    add_group: str
    items: str


class JudgedHealth(NamedTuple):
    """A check's health, and whether it is up and slower than its own limit, or late."""

    status: CheckHealthStatus
    slow: bool = False


@dataclass(frozen=True)
class FilterGroupMatch:
    """What a filter group resolves to when its page renders.

    - `checks`: the checks it shows, at most MAX_GROUP_CHECKS;
    - `more`: how many more match than it shows;
    - `hidden`: the health of those it does not show, as far as it was read;
    - `resolved`: False for a group past the page's first MAX_FILTER_GROUPS
      filter groups (a page stored before the cap), which is not read at all.
    """

    checks: list[DashboardCheck] = field(default_factory=list)
    more: int = 0
    hidden: dict[UUID, JudgedHealth] = field(default_factory=dict)
    resolved: bool = True

    @property
    def left_out(self) -> bool:
        """Whether any check it matches, or may match, is not shown."""
        return self.more > 0 or not self.resolved


@dataclass(frozen=True)
class DashboardItemUrls:
    """Finished hrefs for one dashboard item. The item routes address an item by
    its position, so each href is built for the index the item renders at."""

    remove: str
    rename_group: str
    update_group_filters: str
    sort: str


@dataclass(frozen=True)
class DashboardItemShown:
    """What one dashboard item shows, resolved for it by the view: the template
    renders these and looks nothing up by index or id.

    - `matching_checks`: a filter group's matching checks;
    - `group_checks`: a container group's checks in display order, each id with
      its check (None when the check is gone);
    - `check`: a check item's check (None when it is gone);
    - `match`: a filter group's whole match, with the count it leaves out and
      whether the page resolved it.
    """

    matching_checks: list[Any] = field(default_factory=list)
    group_checks: list[tuple[Any, Any]] = field(default_factory=list)
    check: Any = None
    match: FilterGroupMatch | None = None


class StatusPageRow(StatusPageInDB):
    """A status page as the list page shows it, with its links."""

    urls: StatusPageUrls
