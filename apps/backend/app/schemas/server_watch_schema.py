"""How an agent watches this server, as the agent says it in each heartbeat."""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, Field
from pydantic import ValidationError as InvalidDataError

from app.schemas.base_schema import BaseSchema, PlainText

_LONGEST_ERROR = 200


def _cut(text: str) -> str:
    return text[:_LONGEST_ERROR]


class WatchWay(BaseSchema):
    """One way the agent tells its owner, and how its last message went."""

    way: PlainText = Field(..., max_length=32, description="`email` or `webhook`")
    last_tried_at: AwareDatetime | None = Field(
        None, description="When it last tried a message, a test included"
    )
    last_sent_at: AwareDatetime | None = Field(
        None, description="When a message, a test included, was last taken"
    )
    error: Annotated[PlainText, AfterValidator(_cut)] | None = Field(
        None, description="Why the last one was not taken; null when it was"
    )


class AgentServerWatch(BaseSchema):
    """The agent tells its owner itself when it cannot reach this server, or when the
    server says that it cannot send alerts."""

    ways: list[WatchWay] = Field(..., max_length=10)
    test_every_days: int = Field(
        0, ge=0, le=3650, description="How often it sends a test message; 0 for never"
    )

    @property
    def state(self) -> str:
        """In a word, for a page: whether what it would tell arrives."""
        if any(way.error for way in self.ways):
            return "message not sent"
        if all(way.last_sent_at for way in self.ways):
            return "works"
        return "not tried yet"


def read_server_watch(said: Any) -> AgentServerWatch | None:
    """`said` as a watch; None for what is none, since a heartbeat is never refused for
    it and a page never fails over it."""
    if said is None or isinstance(said, AgentServerWatch):
        return said
    try:
        return AgentServerWatch.model_validate(said)
    except InvalidDataError:
        return None


ReportedServerWatch = Annotated[
    AgentServerWatch | None, BeforeValidator(read_server_watch)
]


class WatchingAgent(BaseSchema):
    """An agent that watches this server."""

    agent_id: UUID
    agent_name: str | None
    is_online: bool
    last_seen: datetime
    watch: AgentServerWatch
