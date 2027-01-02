"""
Registration keys view service — context building for the admin
registration-keys management UI.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.schemas.auth_schema import AuthedUser
from app.schemas.registration_key_schema import (
    RegistrationKeyCreate,
    RegistrationKeyRevoke,
)
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.registration_keys")


class RegistrationKeysViewService:
    """View-layer wrapper for registration-key admin endpoints."""

    @staticmethod
    def build_create_form_context(
        request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """Empty-form partial context for the 'new key' modal."""
        return {
            "request": request,
            "current_user": current_user,
            "key": None,  # None signals "create mode" to the template
            "create_url": str(request.app.url_path_for("registration_keys.create")),
        }

    @staticmethod
    @spanned()
    async def create_key(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        name: str,
        description: str | None,
    ) -> dict[str, Any]:
        """
        Create a key (delegates to core) and build the
        'created — copy this once' panel context with the plaintext value.
        """
        data = RegistrationKeyCreate(
            name=name, description=description if description else None
        )
        key, plaintext_key = await RegistrationKeyCoreService.create_key(
            db, data, created_by=current_user.username
        )
        logger.info(
            "Created registration key",
            extra={"key_name": key.name, "key_id": str(key.id)},
        )
        return {
            "request": request,
            "current_user": current_user,
            "key": key,
            "plaintext_key": plaintext_key,
        }

    @staticmethod
    @spanned()
    async def revoke_key(
        db: AsyncSession, current_user: AuthedUser, key_id: UUID, reason: str | None
    ) -> None:
        """Revoke a key, as the signed-in user."""
        await RegistrationKeyCoreService.revoke_key(
            db,
            key_id,
            RegistrationKeyRevoke(reason=reason),
            revoked_by=current_user.username,
        )
        logger.info(
            "Revoked registration key",
            extra={"key_id": str(key_id)},
        )

    @staticmethod
    @spanned()
    async def delete_key(
        db: AsyncSession, current_user: AuthedUser, key_id: UUID
    ) -> None:
        """Take a key out of use, as the signed-in user: it is revoked, and its
        record kept. One already revoked stays as recorded."""
        await RegistrationKeyCoreService.delete_key(
            db, key_id, revoked_by=current_user.username
        )
        logger.info(
            "Deleted registration key",
            extra={"key_id": str(key_id)},
        )
