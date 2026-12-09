"""
User schemas - Pydantic models for user management.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enum_model import UserRole
from app.schemas.base_schema import PlainText, StorableText

_USERNAME = re.compile(r"[A-Za-z0-9._-]+")


class UserCreate(BaseModel):
    """Request schema for creating a new user."""

    username: StorableText = Field(
        ..., min_length=3, max_length=100, description="Username (unique)"
    )
    # The password policy (Settings > Security) is applied by the core service
    # that creates the user, from the stored settings, not here.
    password: StorableText = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Password (the password policy applies)",
    )
    role: UserRole = Field(
        UserRole.VIEWER, description="User role: admin, editor, viewer"
    )
    full_name: PlainText | None = Field(None, max_length=255, description="Full name")
    is_active: bool = Field(True, description="Whether user is active")
    must_change_password: bool = Field(
        False, description="Force password change on first login"
    )

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        """Hold a username to ASCII letters, digits and `_ - .`, so no username can be
        written with lookalike letters from another script (Cyrillic, fullwidth)."""
        if not _USERNAME.fullmatch(v):
            raise ValueError(
                "Username can only contain letters A-Z, numbers, underscores, hyphens, "
                "and periods"
            )
        return v

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "username": "johndoe",
                "password": "SecurePass123",
                "role": "editor",
                "full_name": "John Doe",
                "is_active": True,
                "must_change_password": False,
            }
        }
    )


class UserUpdate(BaseModel):
    """Request schema for updating a user."""

    role: UserRole | None = Field(None, description="User role")
    full_name: PlainText | None = Field(None, max_length=255, description="Full name")
    is_active: bool | None = Field(None, description="Whether user is active")
    must_change_password: bool | None = Field(None, description="Force password change")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "role": "admin",
                "full_name": "John Smith",
                "is_active": True,
            }
        }
    )


class UserResponse(BaseModel):
    """Response schema for user data."""

    id: UUID
    username: str
    role: UserRole
    full_name: str | None = None
    is_active: bool
    must_change_password: bool
    last_login_at: datetime | None = None
    password_changed_at: datetime | None = None
    failed_login_attempts: int
    locked_until: datetime | None = None
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserStatsResponse(BaseModel):
    """Response schema for user statistics."""

    total_users: int
    active_users: int
    admin_count: int
    editor_count: int
    viewer_count: int
    locked_accounts: int


@dataclass(frozen=True)
class UserUrls:
    """Finished hrefs for one user row (fw.url_assembly_in_view)."""

    edit_form: str
    update: str
    unlock: str
    delete: str
    reset_password: str
