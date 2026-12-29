"""Pydantic schemas for finding failed results across every check."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field

from app.core.query_params import empty_to_none
from app.models.enum_model import CheckErrorType, CheckFailureKind, CheckType
from app.schemas.admin_check_result_schema import ShownErrorKind
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.base_schema import MAX_TAG_LENGTH, DisplayName
from app.schemas.paginated_response_schema import PaginatedResponse

# How far back failed results are searched: a week.
MAX_SEARCH_HOURS = 168

# A blank field of a query asks for nothing.
_BLANK_IS_NONE = BeforeValidator(empty_to_none)


class FailedResultsQuery(BaseModel):
    """Which failed results are looked for: those that match every field given."""

    hours: int = Field(
        24, ge=1, le=MAX_SEARCH_HOURS, description="How many hours back; 168 is a week"
    )
    error_contains: Annotated[
        Annotated[DisplayName, Field(max_length=255)] | None, _BLANK_IS_NONE
    ] = Field(
        None,
        description="Text in the error, whatever its case. A viewer's token searches "
        "each error as it is shown it: for most the kind in words, such as TLS "
        "handshake failed, never what the target answered",
    )
    error_kind: Annotated[CheckFailureKind | None, _BLANK_IS_NONE] = Field(
        None, description="What kind of failure, as the agent named it"
    )
    error_type: Annotated[CheckErrorType | None, _BLANK_IS_NONE] = Field(
        None, description="The broad category of the failure"
    )
    http_status: Annotated[
        Annotated[int, Field(ge=100, le=599)] | None, _BLANK_IS_NONE
    ] = Field(None, description="The status code answered, such as 503")
    agent_id: Annotated[UUID | None, _BLANK_IS_NONE] = Field(
        None, description="Only this agent's own checks"
    )
    check_type: Annotated[CheckType | None, _BLANK_IS_NONE] = Field(
        None, description="Only checks of this type"
    )
    tag: Annotated[
        Annotated[DisplayName, Field(max_length=MAX_TAG_LENGTH)] | None, _BLANK_IS_NONE
    ] = Field(None, description="Only checks with this tag")
    search: Annotated[
        Annotated[DisplayName, Field(max_length=255)] | None, _BLANK_IS_NONE
    ] = Field(None, description="Only checks whose name or target holds this")
    page: int = Field(1, ge=1, le=MAX_PAGE)
    per_page: int = Field(50, ge=1, le=200)


class FailedCheck(BaseModel):
    """A check with failed results that match, and the newest of them."""

    check_id: UUID
    check_name: str
    check_type: CheckType
    count: int = Field(description="How many of its failed results match")
    first_seen: datetime
    last_seen: datetime
    result_id: UUID = Field(
        description="The newest one's, as is all below; get_check_result reads it whole"
    )
    error: str | None = Field(None, description="Its first 300 characters")
    error_kind: ShownErrorKind = None
    error_type: CheckErrorType | None = None
    http_status_code: int | None = None


class FailedCheckPage(PaginatedResponse[FailedCheck]):
    """One page of checks, the one that failed last first."""


class FailedResults(BaseModel):
    """The failed results that match, by check."""

    since: datetime = Field(
        description="Since when results were searched: later than asked when the errors "
        "were too many and too different, or too long, to read them all"
    )
    result_count: int = Field(description="How many match, over every check")
    checks: FailedCheckPage
