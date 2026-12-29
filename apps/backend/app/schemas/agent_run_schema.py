"""The history of an agent's runs, as the admin API and the web show it."""

from datetime import datetime
from uuid import UUID

from pydantic import Field

from app.models.enum_model import AgentRunState
from app.schemas.base_schema import BaseSchema

# How many runs of an agent are kept, the newest: one its container restarts every few
# seconds adds no more than these.
RUNS_KEPT = 200


class AgentRunResponse(BaseSchema):
    """One run of an agent."""

    run_id: UUID = Field(..., description="The run's id, the agent's `agent_run_id`")
    started_at: datetime = Field(..., description="When the agent started")
    state: AgentRunState = Field(
        ...,
        description="running; stopped: the agent said that it was stopping; silent: it "
        "did not (killed, or its host or its network went down); unknown: the server "
        "was refusing its heartbeats (paused, disabled, archived, its key revoked), or "
        "was being upgraded to the release that keeps this history",
    )
    ended_at: datetime | None = Field(
        ...,
        description="When it said that it was stopping, else when it was last heard "
        "from; null while it runs",
    )
    uptime_seconds: int = Field(
        ..., description="From its start to its end, or to now while it runs"
    )


class AgentRunHistory(BaseSchema):
    """An agent's runs, newest first, and what all those kept say of it."""

    runs: list[AgentRunResponse]
    runs_kept: int = Field(
        ..., description="How many runs are kept, 200 at most: the figures are of them"
    )
    stopped_cleanly: int = Field(..., description="Runs that ended with a word of it")
    went_silent: int = Field(..., description="Runs that ended without one")
    clean_stop_percent: float | None = Field(
        ...,
        description="Clean stops, of the runs that ended and are known to have stopped "
        "or gone silent; null with none",
    )
    average_uptime_seconds: int | None = Field(
        ..., description="How long those runs lasted, on average; null with none"
    )


class RunStretch(BaseSchema):
    """A part of an agent's timeline as it is drawn: the agent running, or the time
    after a run, of the kind that run ended in."""

    kind: AgentRunState
    label: str
    fill: str
    begins_at: datetime
    ends_at: datetime
    x: float
    width: float
