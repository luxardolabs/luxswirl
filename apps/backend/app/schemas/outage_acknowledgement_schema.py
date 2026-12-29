"""Pydantic schemas for saying that somebody is on an outage."""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

# When an outage began. No result is older than this, and a far older time is one the
# database cannot compare.
OutageStart = Annotated[AwareDatetime, Field(ge=datetime(2000, 1, 1, tzinfo=UTC))]


class OutageAcknowledge(BaseModel):
    """Which outage of the check somebody is on, or nobody is any longer."""

    model_config = ConfigDict(extra="forbid")

    started_at: OutageStart = Field(
        description="The outage's started_at, as it was read: so that one which began "
        "since is not taken for it"
    )


class OutageAcknowledged(BaseModel):
    """Who said that they are on an outage, and when."""

    model_config = ConfigDict(from_attributes=True)

    acknowledged_by: str = Field(description="Username")
    acknowledged_at: datetime
