"""The slowest statements of this database (`StatementStatsCoreService`)."""

from datetime import datetime

from pydantic import Field

from app.models.enum_model import StatementStatsState
from app.schemas.base_schema import BaseSchema


class StatementFigures(BaseSchema):
    """One statement, however many times it ran."""

    statement: str = Field(..., description="Its text, with nothing it held")
    calls: int = Field(..., description="How often it ran")
    total_ms: float = Field(..., description="The time all its runs took together")
    mean_ms: float = Field(..., description="The time a run took on average")
    rows: int = Field(..., description="The rows all its runs returned or changed")


class StatementStats(BaseSchema):
    """The slowest statements, and what the figures cover."""

    state: StatementStatsState
    created: bool = Field(True, description="The extension is in this database")
    statements: list[StatementFigures] = Field(default_factory=list)
    since: datetime | None = Field(None, description="Since when the figures count")
    dropped: bool = Field(
        False, description="The server ran out of room and left out the rarest ones"
    )
    may_reset: bool = Field(False, description="The server's role may start afresh")
    reads_all: bool = Field(
        True, description="The server's role reads other roles' statements too"
    )
