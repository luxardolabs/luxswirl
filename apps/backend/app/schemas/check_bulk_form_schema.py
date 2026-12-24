"""
The Status page's bulk bar and Modify panel, as their forms post them.

"Select all N checks" acts on the checks the page counted, so the form carries
the page's own filters (each named `filter_...`, apart from the fields a Modify
changes), the count it showed and the digest of the checks counted. A field neither form has is refused: a filter
the server does not read would widen the selection without a word.
"""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from app.models.enum_model import CheckHealthStatus, CheckType
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.base_schema import refuse_search_controls
from app.schemas.check_schema import CheckUpdate


def _blank_is_unset(value: object) -> object:
    """A field left blank posts "", which is no value."""
    return None if isinstance(value, str) and not value.strip() else value


def _one_line(value: str | None) -> str | None:
    return None if value is None else refuse_search_controls(value)


_Blank = BeforeValidator(_blank_is_unset)
_TextFilter = Annotated[str | None, _Blank, AfterValidator(_one_line)]


class CheckSelectionForm(BaseModel):
    """The checks a bulk action acts on: those ticked, or every one the page lists."""

    model_config = ConfigDict(extra="forbid")

    select_all: bool
    check_ids: list[UUID] = Field(default_factory=list)
    # The count the page showed, which "Select all" named.
    expected_count: Annotated[int | None, _Blank] = None
    # `shown_digest` of the ids of the checks counted.
    expected_digest: Annotated[str | None, _Blank] = Field(default=None, max_length=64)
    filter_agent_id: Annotated[UUID | None, _Blank] = None
    filter_check_type: Annotated[CheckType | None, _Blank] = None
    filter_status: Annotated[CheckHealthStatus | None, _Blank] = None
    filter_tags: _TextFilter = None
    filter_search: _TextFilter = None
    # The page of the list, for the rows an action swaps in.
    page: int = Field(default=1, ge=1, le=MAX_PAGE)
    per_page: Annotated[int | None, _Blank] = Field(default=None, ge=10, le=200)


class BulkActionForm(CheckSelectionForm):
    """An enable, disable or delete of the selection."""

    action: Literal["enable", "disable", "delete"]


class BulkModifyForm(CheckSelectionForm):
    """What the Modify panel changes on each check; a field left blank is kept."""

    interval: Annotated[int | None, _Blank] = Field(default=None, gt=0, le=86400)
    timeout: Annotated[int | None, _Blank] = Field(default=None, gt=0, le=300)
    retry_attempts: Annotated[int | None, _Blank] = Field(default=None, ge=0, le=10)
    agent_id: Annotated[UUID | None, _Blank] = None
    alert_id: Annotated[UUID | None, _Blank] = None

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if all(
            value is None
            for value in (
                self.interval,
                self.timeout,
                self.retry_attempts,
                self.agent_id,
                self.alert_id,
            )
        ):
            raise ValueError("A bulk modify needs at least one field to change")
        return self

    def update_fields(self) -> CheckUpdate:
        """The settings to change on each check."""
        changes = {
            "interval_seconds": self.interval,
            "timeout_seconds": self.timeout,
            "retry_attempts": self.retry_attempts,
        }
        return CheckUpdate.model_validate(
            {name: value for name, value in changes.items() if value is not None}
        )
