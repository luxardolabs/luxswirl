"""
Pydantic schemas for checks on the admin API.

A check is addressed by its own id there, so the agent it runs on is a field
of the body, not a segment of the path. A body field the API does not take is
refused (422), never silently dropped, and a field every check must have
cannot be set to null.
"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.models.enum_model import CheckHealthStatus, ImportMode
from app.schemas.base_schema import (
    MAX_TAG_LENGTH,
    CheckTagList,
    TagList,
    refuse_search_controls,
)
from app.schemas.check_assertion_schema import assertions_bounded
from app.schemas.check_schema import (
    BulkCheckCreateRequest,
    CheckCreate,
    CheckResponse,
    CheckUpdate,
    ScriptParamsField,
    ScriptRefField,
)
from app.schemas.check_type_schema import AgentCheckType
from app.schemas.import_export_schema import CheckExport
from app.schemas.paginated_response_schema import PaginatedResponse

# Fields every check has: a change may set them, never clear them.
_REQUIRED = (
    "display_name",
    "check_type",
    "target",
    "enabled",
    "timeout_seconds",
    "retry_interval_seconds",
    "assignment_mode",
)


class AdminCheckCreate(CheckCreate):
    """A new check, and the agent it belongs to."""

    model_config = ConfigDict(extra="forbid")

    agent_id: UUID = Field(..., description="The agent the check belongs to")

    def to_check_create(self) -> CheckCreate:
        return CheckCreate(**self.model_dump(exclude={"agent_id"}, exclude_unset=True))


class TagChange(BaseModel):
    """What a change does to a check's tags: `tags` replaces them all, `add_tags` and
    `remove_tags` change only the ones they name."""

    # Stripped as CheckUpdate strips, so a tag is added and removed as it is stored.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    tags: CheckTagList | None = Field(None, description="Replace every tag with these")
    add_tags: CheckTagList | None = Field(
        None, description="Tags to add, the check's others kept; not with `tags`"
    )
    remove_tags: TagList | None = Field(
        None, description="Tags to take off, the check's others kept; not with `tags`"
    )

    @model_validator(mode="after")
    def _tags_one_way(self) -> Self:
        if "tags" in self.model_fields_set and (self.add_tags or self.remove_tags):
            raise ValueError("Send tags, or add_tags and remove_tags, not both")
        both = set(self.add_tags or ()) & set(self.remove_tags or ())
        if both:
            raise ValueError("The same tag is in add_tags and in remove_tags")
        return self


class _AdminCheckChange(CheckUpdate):
    """Settings of a check to change: only those sent, none cleared if required."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _required_not_cleared(self) -> Self:
        cleared = [
            f
            for f in _REQUIRED
            if f in self.model_fields_set and getattr(self, f) is None
        ]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self


class AdminCheckUpdate(_AdminCheckChange, TagChange):
    """A change to a check: only the fields sent, none of them cleared if required."""

    def settings(self) -> CheckUpdate:
        """The change without `add_tags` and `remove_tags`, which are not settings."""
        return CheckUpdate(
            **self.model_dump(exclude={"add_tags", "remove_tags"}, exclude_unset=True)
        )


class AdminCheckClone(_AdminCheckChange):
    """What a clone changes from its source, and the agent it goes to."""

    agent_id: UUID | None = Field(
        None, description="The agent the clone belongs to; the source's when omitted"
    )

    def overrides(self) -> CheckUpdate:
        return CheckUpdate(**self.model_dump(exclude={"agent_id"}, exclude_unset=True))


class CheckPage(PaginatedResponse[CheckResponse]):
    """One page of checks."""


# The most checks one bulk request names.
BULK_MAX = 10_000

DryRunField = Annotated[
    bool,
    Field(
        description="Judge the call and say what it would do to each check, with "
        "nothing changed or queued",
    ),
]

# One line of text a filter matches; a blank one is refused, not read as no filter.
SearchText = Annotated[
    str, StringConstraints(min_length=1), AfterValidator(refuse_search_controls)
]


class AdminCheckFilters(BaseModel):
    """The filters a list of checks takes, naming the checks a bulk action is for. A
    filter the list does not take is refused: one not read would widen the selection."""

    model_config = ConfigDict(extra="forbid")

    agent_id: UUID | None = Field(None, description="Only this agent's checks")
    check_type: AgentCheckType | None = Field(
        None, description="Only checks of this type"
    )
    enabled_only: bool = Field(False, description="Only enabled checks")
    tag: SearchText | None = Field(
        None, max_length=MAX_TAG_LENGTH, description="Only checks with this tag"
    )
    search: SearchText | None = Field(
        None, max_length=255, description="Match the check's name or target"
    )
    status: CheckHealthStatus | None = Field(
        None, description="Only checks of this health"
    )


class AdminBulkChecks(BaseModel):
    """The checks a bulk action applies to: by id, or every one `filters` match, with
    how many the caller expects, so that a filter never reaches further than meant."""

    model_config = ConfigDict(extra="forbid")

    check_ids: list[UUID] = Field(
        default_factory=list,
        max_length=BULK_MAX,
        description="The checks, by id; not with `filters`",
    )
    filters: AdminCheckFilters | None = Field(
        None,
        description="In place of check_ids: every check these match, as in the list",
    )
    expected_count: int | None = Field(
        None,
        ge=1,
        le=BULK_MAX,
        description="Required with `filters`: how many checks they match. With any "
        "other number matching, nothing is done",
    )
    dry_run: DryRunField = False

    @model_validator(mode="after")
    def _selected_one_way(self) -> Self:
        if self.filters is None:
            if self.expected_count is not None:
                raise ValueError("expected_count goes with filters")
            if not self.check_ids:
                raise ValueError("Name the checks: check_ids, or filters")
        elif self.check_ids:
            raise ValueError("Send check_ids or filters, not both")
        elif self.expected_count is None:
            raise ValueError("filters need expected_count: how many checks they match")
        return self

    @property
    def ids(self) -> list[UUID]:
        """`check_ids` once each, in the order sent."""
        return list(dict.fromkeys(self.check_ids))


class AdminBulkModify(AdminBulkChecks, TagChange):
    """What a bulk modify changes on every check it names: at least one field."""

    interval_seconds: int | None = Field(None, gt=0, le=86400)
    timeout_seconds: int | None = Field(None, gt=0, le=300)
    retry_attempts: int | None = Field(None, ge=0, le=10)
    agent_id: UUID | None = Field(None, description="Move the checks to this agent")
    alert_id: UUID | None = Field(None, description="Assign this alert to the checks")
    script_ref: ScriptRefField = None
    script_params: ScriptParamsField = None

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        changed = self.model_fields_set - AdminBulkChecks.model_fields.keys()
        if not changed:
            raise ValueError("A bulk modify needs at least one field to change")
        cleared = [f for f in changed if getattr(self, f) is None]
        if cleared:
            raise ValueError(f"These fields cannot be null: {', '.join(cleared)}")
        return self

    @property
    def sets_script(self) -> bool:
        """Whether it changes what a synthetic check runs."""
        return self.script_ref is not None or self.script_params is not None

    def update_fields(self) -> CheckUpdate:
        """The per-check field changes, as the bulk modify job applies them."""
        return CheckUpdate(
            **self.model_dump(
                include={
                    "interval_seconds",
                    "timeout_seconds",
                    "retry_attempts",
                    "tags",
                    "script_ref",
                    "script_params",
                },
                exclude_unset=True,
            )
        )


class TagCount(BaseModel):
    """A tag, and how many checks carry it."""

    tag: str
    count: int


class CheckCounts(BaseModel):
    """How many checks match a filter, and the tags they carry, most used first."""

    total: int
    tags: list[TagCount]


# What a call would do to one check. `skip` is an import's `merge`, which leaves a check
# of the name as it is.
DryRunOutcome = Literal[
    "create", "update", "enable", "disable", "delete", "skip", "refuse"
]


class DryRunCheck(BaseModel):
    """One check a dry run judged."""

    check_id: UUID | None = Field(description="Null for one that would be made")
    name: str
    outcome: DryRunOutcome
    reason: str | None = Field(
        None,
        description="Why it is refused, or would be made without the parent it names",
    )


class BulkCheckResult(BaseModel):
    """What a bulk action did: every check named is a success or a failure. A dry run
    counts what it would do, and has the fields after `errors` too."""

    success_count: int
    failure_count: int
    errors: list[str]
    dry_run: bool = Field(False, description="True when nothing was changed or queued")
    skipped_count: int = Field(
        0, description="Entries of an import in `merge` whose name the agent has"
    )
    moved_up_count: int = Field(
        0, description="Checks a delete would move up to another parent"
    )
    checks: list[DryRunCheck] = Field(
        default_factory=list, description="Each check, the refused ones first"
    )
    not_listed_count: int = Field(0, description="Checks left out of `checks`")


class AdminCheckDependents(BaseModel):
    """The whole set of checks that depend on a check; any other is detached."""

    model_config = ConfigDict(extra="forbid")

    dependent_ids: list[UUID] = Field(default_factory=list, max_length=BULK_MAX)


class DependentsChange(BaseModel):
    """How many dependents a replacement attached and detached."""

    added: int
    removed: int


class AdminBulkCreateItem(BulkCheckCreateRequest):
    """One URL to make a check from; a field it does not take is refused."""

    model_config = ConfigDict(extra="forbid")


class AdminBulkCreate(BaseModel):
    """One check per URL on an agent, each given the alerts named."""

    model_config = ConfigDict(extra="forbid")

    agent_id: UUID = Field(..., description="The agent the new checks run on")
    items: Annotated[list[AdminBulkCreateItem], BeforeValidator(assertions_bounded)] = (
        Field(..., min_length=1, max_length=BULK_MAX)
    )
    alert_ids: list[UUID] = Field(default_factory=list, max_length=100)
    dry_run: DryRunField = False


class AdminCheckImport(BaseModel):
    """Checks to import onto an agent, in the export's form.

    Every entry is held to that form here, so one the import cannot take is a
    422 naming it and nothing is queued. A check the database then refuses
    when the job runs is that entry's error, never the rest's.
    """

    model_config = ConfigDict(extra="forbid")

    mode: ImportMode = Field(
        ImportMode.MERGE,
        description="`merge` skips a check whose name the agent has; `replace` overwrites it",
    )
    checks: Annotated[list[CheckExport], BeforeValidator(assertions_bounded)] = Field(
        ..., min_length=1, max_length=BULK_MAX
    )
    dry_run: DryRunField = False
