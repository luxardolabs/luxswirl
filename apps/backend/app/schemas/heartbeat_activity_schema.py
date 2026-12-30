"""
Heartbeat activity schemas - the calls a heartbeat's job made, and its runs.
"""

from datetime import datetime
from typing import Annotated, NamedTuple
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enum_model import HeartbeatCallKind, HeartbeatRunState, UnusualRun
from app.schemas.base_schema import PlainText
from app.schemas.paginated_response_schema import PaginatedResponse

# What a heartbeat keeps, the newest first. A nightly job's is years of runs.
CALLS_KEPT = 1_000
RUNS_KEPT = 1_000
# Of its calls' texts together, in bytes: each is at most 4 KB.
TEXT_KEPT_BYTES = 1024 * 1024

MIN_RUN_SECONDS = 60
MAX_RUN_SECONDS = 7 * 86_400
MAX_KEYWORDS = 10

MAX_RUN_HELP = (
    "How long one run may take, in seconds, before the check is down: counted from "
    "the job's call of `/start`. It can be longer than the grace: a run within it is "
    "waited for. Null for no limit"
)
UNUSUAL_HELP = (
    "Count a run that took much longer or much less time than the job's others as a "
    "failure: twice or half the mean of its last 7 good runs, once there are 5"
)
MUST_HELP = (
    "What the text sent with a good call must have, each of them, or it counts as a "
    "failure. Read in the last 4 KB, as it is kept; upper and lower case differ"
)
MUST_NOT_HELP = "What the text sent with a good call must not have, any of them"

Keywords = Annotated[
    list[Annotated[PlainText, Field(min_length=1, max_length=200)]],
    Field(max_length=MAX_KEYWORDS),
]


class EndedRun(NamedTuple):
    """The run a call ended."""

    run_seconds: float
    # What its others usually take, when it is unlike them.
    unlike_usual: float | None = None


class HeartbeatCallResponse(BaseModel):
    """One call."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    called_at: datetime
    kind: HeartbeatCallKind | None = Field(
        None, description="Null for a kind that a later release wrote"
    )
    exit_status: int | None = None
    run_id: UUID | None = Field(None, description="The `rid` the job gave")
    failure: str | None = Field(
        None,
        description="Why the call counts as a failure, a keyword rule it broke for one; "
        "null for a good call, a start and a note",
    )
    source_address: str | None = Field(
        None, description="Where the call came from. Null for a viewer"
    )
    user_agent: str | None = Field(
        None, description="What the client called itself. Null for a viewer"
    )
    sent_text: bool = Field(..., description="Whether the job sent any text")
    has_text: bool = Field(..., description="Whether that text is still kept")


class HeartbeatCallDetail(HeartbeatCallResponse):
    """One call with its text."""

    text: str | None = Field(
        None,
        description="The end of what the job sent, in its own words, credentials "
        "masked. Null for a viewer, and once it is no longer kept",
    )


class HeartbeatRunResponse(BaseModel):
    """One run that said when it started."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID | None = Field(None, description="The `rid` the job gave")
    started_at: datetime
    ended_at: datetime | None = None
    run_seconds: float | None = Field(None, description="How long it took")
    state: HeartbeatRunState | None = Field(
        None,
        description="running, succeeded, failed, or lost: another began and its end "
        "was never heard",
    )
    exit_status: int | None = None
    overran_at: datetime | None = Field(
        None, description="When it brought the check down for being past its limit"
    )
    unusual: UnusualRun | None = Field(
        None, description="Whether it took much longer or less than the job's others"
    )


class HeartbeatCallPage(PaginatedResponse[HeartbeatCallResponse]):
    """One page of calls, the newest first."""


class HeartbeatRunPage(PaginatedResponse[HeartbeatRunResponse]):
    """One page of runs, the newest first."""
