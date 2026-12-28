"""
Pydantic schemas for the API token domain.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import Field, field_validator

from app.core.authorization import DEFAULT_SCOPES, scope_grants, validate_scope
from app.core.datetime_utils import utc_now
from app.models.enum_model import UserRole
from app.schemas.auth_schema import CurrentUserDTO
from app.schemas.base_schema import BaseSchema, StorableText, TimestampSchema


class ApiTokenCreate(BaseSchema):
    """A new API token: what it is for, what it may do, and how long it lasts."""

    name: StorableText = Field(
        ..., min_length=1, max_length=100, description="What it is for"
    )
    expires_in_days: int | None = Field(
        None, ge=1, le=3650, description="Days until it stops working; None = never"
    )
    scopes: list[StorableText] = Field(
        default_factory=lambda: list(DEFAULT_SCOPES),
        min_length=1,
        max_length=50,
        description="family:action scopes narrowing the user's role; read-only by default",
    )

    @field_validator("scopes")
    @classmethod
    def _known_scopes(cls, scopes: list[str]) -> list[str]:
        unknown = [s for s in scopes if not validate_scope(s)]
        if unknown:
            raise ValueError(f"Unknown scope: {unknown[0]}")
        return list(dict.fromkeys(scopes))

    @field_validator("name")
    @classmethod
    def _printable(cls, name: str) -> str:
        # A NUL is refused by Postgres mid-insert; the rest would garble the list.
        if any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("A token name cannot contain control characters")
        return name


class ApiTokenResponse(TimestampSchema):
    """An API token as its owner sees it: never the token itself."""

    id: UUID = Field(..., description="Token UUID")
    name: str = Field(..., description="What it is for")
    token_prefix: str = Field(..., description="The token's first characters")
    scopes: list[str] = Field(..., description="What the token may do")
    last_used_at: datetime | None = Field(None, description="Last authenticated")
    expires_at: datetime | None = Field(None, description="Stops working at")
    revoked_at: datetime | None = Field(None, description="Revoked at")

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= utc_now()


@dataclass(frozen=True)
class ApiPrincipal:
    """Who an admin-API request acts as: the token's user, and the token."""

    user: CurrentUserDTO
    token_id: UUID
    token_name: str
    token_expires_at: datetime | None
    scopes: tuple[str, ...]

    @property
    def actor_is_admin(self) -> bool:
        """Whether this request may do what only an admin may do to a synthetic
        check (create, change, clone, toggle, delete, select in bulk, attach,
        move or delete with its agent): its user is an admin AND its token
        grants `checks:admin`. A synthetic check runs its script on an agent,
        so a token scoped short of that (an admin's "Read and write") is
        refused, as an editor is."""
        return self.user.role == UserRole.ADMIN and scope_grants(
            self.scopes, "checks:admin"
        )

    @property
    def may_assign_alerts(self) -> bool:
        """Whether this request may put alerts on a check: its token grants
        `alerts:write`."""
        return scope_grants(self.scopes, "alerts:write")

    @property
    def may_read_notifications(self) -> bool:
        """Whether this request may read of the notification providers: its token
        grants `notifications:read`."""
        return scope_grants(self.scopes, "notifications:read")

    @property
    def may_read_agents(self) -> bool:
        """Whether its token grants `agents:read`."""
        return scope_grants(self.scopes, "agents:read")


class ApiWhoAmIResponse(BaseSchema):
    """The user and token behind the calling credential."""

    user_id: UUID = Field(..., description="The token's user")
    username: str = Field(..., description="The user's login name")
    role: UserRole = Field(..., description="The user's role, which the token has")
    token_id: UUID = Field(..., description="The calling token")
    token_name: str = Field(..., description="The calling token's name")
    token_expires_at: datetime | None = Field(
        None, description="When the calling token stops working"
    )
    token_scopes: list[str] = Field(
        ..., description="What the calling token may do, within the role"
    )
