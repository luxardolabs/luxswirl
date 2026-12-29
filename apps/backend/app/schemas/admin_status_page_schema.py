"""
Pydantic schemas for status pages on the admin API.

A page's items are an ordered list of checks and groups, replaced whole. A
group holds either the checks it lists or a filter that picks them when the
page renders, never both. A field the API does not take is refused (422),
never silently dropped.
"""

from collections import Counter
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    WithJsonSchema,
    model_validator,
)

from app.schemas.base_schema import (
    AgentTag,
    NoteText,
    PlainText,
    StorableText,
    Tag,
)
from app.schemas.check_type_schema import AgentCheckType
from app.schemas.paginated_response_schema import PaginatedResponse
from app.schemas.status_page_schema import StatusBarMinutes

# The most items one page holds, checks one group lists, checks one page names
# in all (its check items and its groups' lists together), and groups one page
# holds that pick their checks by a filter. A new page is held to them here; a
# change to a stored page may keep what it already holds past them, never grow
# it, so `StatusPageCoreService` judges that against the stored page.
#
# What bounds a render: the named checks are read in one statement, but each
# filter group resolves its own checks (a count and one page of rows, cut at
# MAX_GROUP_CHECKS by the query's LIMIT, then their latest results, 24 h stats
# and dependents; for a group cut there, the ids and health of all it matches,
# and the rows of those down past the cut), so a render runs a fixed set of
# statements per filter group and resolves only the page's first
# MAX_FILTER_GROUPS of them. The health past the cuts is read for at most
# MAX_JUDGED_CHECKS checks a render, whatever its groups match. Every check a
# render resolves is then bound once in the IN list of the bulk uptime and bar
# reads, so MAX_PAGE_CHECKS + MAX_FILTER_GROUPS * MAX_GROUP_CHECKS (20,000) stays
# under the 32,767 parameters PostgreSQL takes in one statement.
MAX_ITEMS = 500
MAX_GROUP_CHECKS = 1000
MAX_PAGE_CHECKS = 10_000
MAX_FILTER_GROUPS = 10
MAX_JUDGED_CHECKS = 5000

# A slug is a URL path segment: letters, digits, hyphens and underscores.
SLUG_PATTERN = r"^[A-Za-z0-9_-]+$"

SortBy = Literal["manual", "name", "status", "latency", "uptime"]
SortDirection = Literal["asc", "desc"]

GroupName = Annotated[PlainText, Field(min_length=1, max_length=255)]
"""A group's name, as the admin API and the web editor both take it."""

# Stored lower-case, as the web UI stores it.
Slug = Annotated[
    StorableText,
    Field(min_length=1, max_length=255, pattern=SLUG_PATTERN),
    AfterValidator(str.lower),
]

# Fields every page has: a change may set them, never clear them.
_REQUIRED = ("name", "slug", "is_public", "status_bar_minutes")


class GroupFilter(BaseModel):
    """The checks a filter group shows: those matching every field set. A check
    matches `tags` when it, or its agent, has any of them, and is left out when it, or
    its agent, has any of `exclude_tags`."""

    model_config = ConfigDict(extra="forbid")

    agent_id: UUID | None = None
    check_type: AgentCheckType | None = None
    tags: list[Tag] = Field(
        default_factory=list,
        max_length=50,
        description=(
            "Any of these: a check matches when it, or its agent, has at least one"
        ),
    )
    exclude_tags: list[Tag] = Field(
        default_factory=list,
        max_length=50,
        description="None of these: a check that has one, or whose agent has one, is "
        "left out, whatever `tags` it has",
    )
    search: PlainText | None = Field(None, max_length=255)

    def stored(self) -> dict[str, Any]:
        """The filter as a page keeps it. `exclude_tags` is in it only when it leaves
        something out, so a page without any reads the same in a release before it."""
        nothing = None if self.exclude_tags else {"exclude_tags"}
        return self.model_dump(mode="json", exclude_none=True, exclude=nothing)


def _not_blank(value: str) -> str:
    """The form that edits a page's tags would not show a blank one."""
    if not value.strip():
        raise ValueError("a tag must not be blank")
    return value


class PageFilter(BaseModel):
    """What every filter group of a page takes on besides its own filter. A check
    matches `tags` when it, or its agent, has any of them."""

    model_config = ConfigDict(extra="forbid")

    agent_id: UUID | None = Field(None, description="Only checks of this agent")
    tags: list[Annotated[AgentTag, AfterValidator(_not_blank)]] = Field(
        default_factory=list,
        max_length=50,
        description="Only checks that have, or whose agent has, at least one of these",
    )

    @property
    def says_nothing(self) -> bool:
        return self.agent_id is None and not self.tags


# An agent id no agent has: a filter that cannot be read names it, and so matches no
# check. A page shows less than it was meant to then, never more.
NO_AGENT = UUID(int=0)


def page_filter(config: dict[str, Any] | None) -> PageFilter | None:
    """The filter a page's stored config holds; None when it holds none."""
    if config is None or config.get("filter") is None:
        return None
    try:
        stored = PageFilter.model_validate(config["filter"])
    except ValidationError:
        return PageFilter(agent_id=NO_AGENT)
    return None if stored.says_nothing else stored


class CheckItem(BaseModel):
    """One check, shown on its own."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["check"]
    check_id: UUID


class GroupItem(BaseModel):
    """A named group: the checks it lists, or those its filter picks."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["group"]
    name: GroupName
    collapsed: bool = Field(False, description="Drawn closed until a visitor opens it")
    sort_by: SortBy = "manual"
    sort_direction: SortDirection = "asc"
    checks: list[UUID] | None = Field(
        None,
        description=(
            f"At most {MAX_GROUP_CHECKS}; a group stored with more keeps what it "
            "lists, never more"
        ),
    )
    filter: GroupFilter | None = None

    @model_validator(mode="after")
    def _checks_or_filter(self) -> Self:
        if (self.checks is None) == (self.filter is None):
            raise ValueError("A group takes either checks or a filter, not both")
        return self


StatusPageItem = Annotated[CheckItem | GroupItem, Field(discriminator="type")]


def named_check_ids(items: list[StatusPageItem]) -> list[UUID]:
    """Every check the items name, once each, in order."""
    ids: list[UUID] = []
    for item in items:
        if isinstance(item, CheckItem):
            ids.append(item.check_id)
        elif item.checks is not None:
            ids.extend(item.checks)
    return list(dict.fromkeys(ids))


def repeated_check_items(items: list[StatusPageItem]) -> list[UUID]:
    """The checks more than one check item shows on its own, once each."""
    shown = Counter(item.check_id for item in items if isinstance(item, CheckItem))
    return [check_id for check_id, times in shown.items() if times > 1]


def _within_page_cap(items: list[StatusPageItem]) -> list[StatusPageItem]:
    if any(
        len(item.checks or ()) > MAX_GROUP_CHECKS
        for item in items
        if isinstance(item, GroupItem)
    ):
        raise ValueError(f"A group lists at most {MAX_GROUP_CHECKS} checks")
    if len(named_check_ids(items)) > MAX_PAGE_CHECKS:
        raise ValueError(f"A page names at most {MAX_PAGE_CHECKS} checks")
    filter_groups = sum(
        1 for item in items if isinstance(item, GroupItem) and item.filter is not None
    )
    if filter_groups > MAX_FILTER_GROUPS:
        raise ValueError(f"A page holds at most {MAX_FILTER_GROUPS} filter groups")
    if repeated := repeated_check_items(items):
        raise ValueError(f"The check {repeated[0]} is on the page more than once")
    return items


PageItems = Annotated[
    list[StatusPageItem],
    Field(max_length=MAX_ITEMS),
    AfterValidator(_within_page_cap),
]
"""A new page's items, within the caps."""

ReplacedItems = list[StatusPageItem]
"""A stored page's items, replaced whole: judged against the stored page."""


class EditorReorderItem(BaseModel):
    """One item of the web editor's reorder: where it stood, and, for a group
    that lists its checks, the checks it now lists. A check with no place of
    its own (one dragged out of a group) is a new check item, named by its id."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: Literal["group", "check"]
    old_index: int | None = Field(None, ge=0, alias="oldIndex")
    new_index: int | None = Field(None, ge=0, alias="newIndex")
    checks: list[UUID] | None = None
    # Echoed back as the page stores it; read only for a new check item.
    check_id: PlainText | None = Field(None, max_length=64, alias="checkId")

    @model_validator(mode="after")
    def _placed_or_named(self) -> Self:
        if self.old_index is None and (self.type == "group" or self.check_id is None):
            raise ValueError("An item names where it stood, or the check it is")
        return self


EditorReorder = list[EditorReorderItem]
"""The web editor's reorder: judged against the stored page it reorders."""


class AdminStatusPageItems(BaseModel):
    """A page's whole item list, in display order."""

    model_config = ConfigDict(extra="forbid")

    items: ReplacedItems


_PAGE_FILTER = (
    "Every filter group shows only the checks that match this and its own filter. "
    "Checks listed by hand, alone or in a group, are not filtered. Null for none"
)


class AdminStatusPageCreate(BaseModel):
    """A new status page. Private unless `is_public`: a public page is open to
    anyone, signed in or not."""

    model_config = ConfigDict(extra="forbid")

    name: PlainText = Field(..., min_length=1, max_length=255)
    slug: Slug
    description: NoteText | None = Field(None, max_length=1000)
    is_public: bool = False
    status_bar_minutes: StatusBarMinutes = 30
    filter: PageFilter | None = Field(None, description=_PAGE_FILTER)
    items: PageItems = Field(default_factory=list)


class AdminStatusPageUpdate(BaseModel):
    """A change to a page: the fields sent; a field left out is unchanged, and
    `description` or `filter` sent as null is cleared. Items are replaced on their own
    route."""

    model_config = ConfigDict(extra="forbid")

    name: PlainText | None = Field(None, min_length=1, max_length=255)
    slug: Slug | None = None
    description: NoteText | None = Field(None, max_length=1000)
    is_public: bool | None = None
    status_bar_minutes: StatusBarMinutes | None = None
    filter: PageFilter | None = Field(None, description=_PAGE_FILTER)

    @model_validator(mode="after")
    def _required_stay_set(self) -> Self:
        cleared = [
            f
            for f in _REQUIRED
            if f in self.model_fields_set and getattr(self, f) is None
        ]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self


_TEXT = {"type": "string"}

StoredItem = Annotated[
    dict[str, Any],
    WithJsonSchema(
        {
            "title": "StoredItem",
            "description": (
                "One item as the page holds it: a check (`check_id`) or a group (`name`, "
                "with `checks` or `filter`). `order` is its place"
            ),
            "type": "object",
            "properties": {
                "type": {"type": "string", "description": "`check` or `group`"},
                "order": {"type": "integer"},
                "check_id": _TEXT,
                "name": _TEXT,
                "collapsed": {"type": "boolean"},
                "sort_by": _TEXT,
                "sort_direction": _TEXT,
                "checks": {"type": "array", "items": _TEXT},
                "filter": {
                    "type": "object",
                    "properties": {
                        "agent_id": _TEXT,
                        "check_type": _TEXT,
                        "tags": {"type": "array", "items": _TEXT},
                        "search": _TEXT,
                    },
                    "additionalProperties": True,
                },
            },
            "additionalProperties": True,
        }
    ),
]
"""Answered as stored and never judged: an item stored before a rule is still read."""


class AdminStatusPage(BaseModel):
    """A status page, with its items as stored, in display order."""

    id: UUID
    name: str
    slug: str
    description: str | None
    is_public: bool
    status_bar_minutes: int
    filter: PageFilter | None = Field(None, description=_PAGE_FILTER)
    items: list[StoredItem]
    created_at: datetime
    updated_at: datetime


class StatusPagePage(PaginatedResponse[AdminStatusPage]):
    """One page of status pages."""
