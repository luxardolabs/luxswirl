"""
Pydantic schemas for stored secrets.

A secret's value goes in and never comes out: `StoredSecretView`, the one form a secret
is answered in, has no field for it.
"""

from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    SecretStr,
    model_validator,
)

from app.core.shown_digest import shown_digest
from app.schemas.base_schema import BaseSchema, StorableText
from app.schemas.paginated_response_schema import PaginatedResponse
from app.shared.secret_reference import NAME_PATTERN

SHORTEST_VALUE = 8
LONGEST_VALUE = 4096
MAX_ORIGINS = 50
MAX_AGENTS = 1000


def _usable(value: SecretStr) -> SecretStr:
    """A value that is sent as it was typed: none of these messages quotes it."""
    text = value.get_secret_value()
    if text != text.strip():
        raise ValueError("must not start or end with a space or a line break")
    if not text.isprintable():
        raise ValueError("must hold no line break or other control character")
    return value


SecretValue = Annotated[
    SecretStr,
    Field(
        min_length=SHORTEST_VALUE,
        max_length=LONGEST_VALUE,
        description="The value. It is never answered again",
    ),
    AfterValidator(_usable),
]
Origins = Annotated[
    list[StorableText],
    Field(
        max_length=MAX_ORIGINS,
        description="Each address it may be sent to: a scheme, a host and, unless it is "
        "the scheme's own, a port (`https://api.example.com`, `http://10.0.0.5:8123`, "
        "`postgresql://db.example.com`, `mysql://db.example.com`)",
    ),
]
AgentIds = Annotated[
    list[UUID],
    Field(
        min_length=1,
        max_length=MAX_AGENTS,
        description="The agents it may be given to, by id",
    ),
]
Description = Annotated[
    StorableText | None, Field(max_length=1000, description="What it is for")
]
AllowUnverifiedTls = Annotated[
    bool,
    Field(
        description="Let it go where TLS does not prove who answers: a database login "
        "with TLS off or unverified, an https check that does not verify the certificate"
    ),
]
AllowScripts = Annotated[
    bool,
    Field(
        description="Let it be on an agent that runs synthetic checks. Any script on "
        "that agent can read it and send it anywhere, whatever its addresses"
    ),
]
EditorsMayUse = Annotated[
    bool,
    Field(
        description="Let editors set how a check uses it. An editor can then act as it "
        "at its addresses, and can learn it from one that repeats what it is sent"
    ),
]


class StoredSecretCreate(BaseSchema):
    """A new secret."""

    # Kept as typed: a value stripped unasked is another value.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    name: StorableText = Field(
        ...,
        pattern=rf"^{NAME_PATTERN}$",
        description="What checks refer to it by, as {{secret:name}}. It cannot change",
    )
    secret_value: SecretValue
    description: Description = None
    origins: Origins = Field(default_factory=list)
    agent_ids: AgentIds
    allow_unverified_tls: AllowUnverifiedTls = False
    allow_scripts: AllowScripts = False
    editors_may_use: EditorsMayUse = False


class StoredSecretUpdate(BaseSchema):
    """A change of a secret. A field left out stays as it is; adding an address, or
    allowing unverified TLS or scripts, needs `secret_value` again."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    secret_value: SecretValue | None = None
    description: Description = None
    origins: Origins | None = None
    agent_ids: AgentIds | None = None
    allow_unverified_tls: AllowUnverifiedTls | None = None
    allow_scripts: AllowScripts | None = None
    editors_may_use: EditorsMayUse | None = None

    @model_validator(mode="after")
    def _null_only_clears_the_description(self) -> Self:
        for field in self.model_fields_set - {"description"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class StoredSecretView(BaseSchema):
    """A secret as it is answered: everything but its value."""

    id: UUID
    name: str = Field(..., description="Checks refer to it as {{secret:name}}")
    description: str | None = None
    origins: list[str] = Field(..., description="Each address it may be sent to")
    agent_ids: list[UUID] = Field(..., description="The agents it may be given to")
    allow_unverified_tls: bool
    allow_scripts: bool
    editors_may_use: bool
    check_count: int = Field(..., description="How many checks refer to it")
    value_set_at: datetime = Field(..., description="When its value was last set")
    created_by: str | None = None
    updated_by: str | None = None
    created_at: datetime
    updated_at: datetime

    def shown(self) -> str:
        """The digest of what a form of the secret shows, and of its value's age."""
        return shown_digest(
            [
                f"value {self.value_set_at.isoformat()}",
                f"description {self.description!r}",
                f"tls {self.allow_unverified_tls}",
                f"scripts {self.allow_scripts}",
                f"editors {self.editors_may_use}",
                *(f"origin {origin}" for origin in self.origins),
                *(f"agent {agent_id}" for agent_id in self.agent_ids),
            ]
        )


class StoredSecretPage(PaginatedResponse[StoredSecretView]):
    """One page of secrets, by name."""
