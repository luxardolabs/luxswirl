"""Pydantic schemas for saying that somebody is on an outage."""

from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class OutageAcknowledge(BaseModel):
    """Which outage of the check somebody is on."""

    model_config = ConfigDict(extra="forbid")

    started_at: AwareDatetime = Field(
        description="The outage's started_at, as it was read: so that one which began "
        "since is not acknowledged in its place"
    )


class OutageAcknowledged(BaseModel):
    """Who said that they are on an outage, and when."""

    model_config = ConfigDict(from_attributes=True)

    acknowledged_by: str = Field(description="Username")
    acknowledged_at: datetime
