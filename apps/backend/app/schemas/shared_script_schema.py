"""
Pydantic schemas for shared scripts: one synthetic script that several checks run.
"""

from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from app.schemas.base_schema import BaseSchema, StorableText
from app.schemas.paginated_response_schema import PaginatedResponse
from app.shared.secret_reference import NAME_PATTERN

# Far past any script, and within what a page's form can post.
LONGEST_SCRIPT = 200_000

ScriptCode = Annotated[
    StorableText,
    Field(
        min_length=1,
        max_length=LONGEST_SCRIPT,
        description="Python (Playwright async): `async def run_check(page, target, "
        "params)`, where `target` is the check's own and `params` its script_params",
    ),
]
Description = Annotated[
    StorableText | None,
    Field(max_length=1000, description="What it checks, and the parameters it takes"),
]


class SharedScriptCreate(BaseSchema):
    """A new shared script."""

    model_config = ConfigDict(extra="forbid")

    name: StorableText = Field(
        ...,
        pattern=rf"^{NAME_PATTERN}$",
        description="What checks refer to it by, as script_ref. It cannot change",
    )
    script_code: ScriptCode
    description: Description = None


class SharedScriptUpdate(BaseSchema):
    """A change of a shared script. New code runs in every check that names it."""

    model_config = ConfigDict(extra="forbid")

    script_code: ScriptCode | None = None
    description: Description = None

    @model_validator(mode="after")
    def _code_is_not_cleared(self) -> Self:
        if "script_code" in self.model_fields_set and self.script_code is None:
            raise ValueError("script_code cannot be null")
        return self


class SharedScriptView(BaseSchema):
    """A shared script, and what a change of it reaches."""

    id: UUID
    name: str = Field(..., description="Checks refer to it as script_ref")
    description: str | None = None
    script_code: str
    check_count: int = Field(..., description="How many checks run it, enabled or not")
    agent_count: int = Field(
        ..., description="How many agents those checks may run on: where its code goes"
    )
    created_by: str | None = None
    updated_by: str | None = None
    created_at: datetime
    updated_at: datetime


class SharedScriptPage(PaginatedResponse[SharedScriptView]):
    """One page of shared scripts, by name."""
