"""
Ping schema - what a heartbeat's job is answered.
"""

from pydantic import Field

from app.schemas.base_schema import BaseSchema


class PingAnswer(BaseSchema):
    """The call was taken."""

    received: bool = Field(True, description="The call was recorded")
