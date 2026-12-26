"""
Pydantic schemas for a check run once because someone asked.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enum_model import CheckErrorType, CheckRunStatus
from app.schemas.admin_check_result_schema import ShownErrorKind
from app.schemas.base_schema import BaseSchema, StorableJson

# The longest one request waits for a run: many clients give a call up at 60 s.
MAX_WAIT_SECONDS = 50


class RunCheckNow(BaseModel):
    """Which of a check's agents is to run it."""

    model_config = ConfigDict(extra="forbid")

    agent_id: UUID | None = Field(
        None,
        description="The agent to run it on; needed only when several run the check",
    )


class CheckRunResult(BaseModel):
    """What the run found."""

    success: bool
    latency_ms: float | None = None
    error: str | None = None
    error_type: CheckErrorType | None = None
    error_kind: ShownErrorKind = None
    http_status_code: int | None = None
    http_response_time_ms: float | None = None
    metrics: dict[str, Any] | None = Field(
        None,
        description="The check type's own measurements (DNS records, row counts, ...)",
    )
    response_data: str | None = None


class CheckRunResponse(BaseModel):
    """A run someone asked for, and what came of it."""

    id: UUID
    agent_id: UUID = Field(description="The agent it runs on")
    check_id: UUID | None = Field(
        None, description="The saved check it is a run of; null for one not saved"
    )
    status: CheckRunStatus = Field(
        description="waiting for its agent to take it, running, finished (it has a "
        "`result`, whether the check passed or failed), or failed (it has none, and "
        "`error` says why)"
    )
    requested_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: CheckRunResult | None = None
    error: str | None = Field(None, description="Why the run has no result")
    stored: bool = Field(
        description="Whether the result is also stored as the check's own, as its "
        "scheduled runs are. Never for a check not saved, nor a disabled one"
    )
    will_retry: bool = Field(
        False,
        description="Whether `result` is a failed first attempt the agent tries again, "
        "as the check's retries say, before it stores the last one",
    )
    message: str | None = Field(None, description="What a run still open waits for")


# ── The agent protocol ───────────────────────────────────────────────────────


class CheckRunOrder(BaseSchema):
    """One run handed to its agent."""

    run_id: UUID
    check: dict[str, Any] = Field(
        description="The check, in the form of the agent's check list"
    )
    report: bool = Field(
        description="Whether to run it as a scheduled run: retried, and reported"
    )


class CheckRunClaim(BaseSchema):
    """The runs an agent takes."""

    runs: list[CheckRunOrder] = Field(default_factory=list)
    block_private_networks: bool | None = Field(
        None,
        description="Whether the agent refuses private-network addresses as it "
        "connects; null, with no run, changes nothing",
    )


class CheckRunAnswer(BaseSchema):
    """What an agent answers for a run."""

    result: StorableJson = Field(
        description="The result, in the form of a report's (validated as one)"
    )
    will_retry: bool = Field(
        False, description="Whether the agent tries the check again, as it retries"
    )


class CheckRunTaken(BaseSchema):
    """Whether the server took a run's answer."""

    taken: bool = Field(description="False when the run was given up meanwhile")
