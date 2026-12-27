"""What the check forms show, and read back, of a check's request and its secrets."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.check_schema import CheckView
from app.services.core.stored_secret_core_service import StoredSecretCoreService

async def request_form_context(
    db: AsyncSession, current_user: AuthedUser, check: CheckView | None = None
) -> dict[str, Any]:
    """The headers of `check` as the form shows them, `Name: value` one a line, and the
    secrets the reader may refer to."""
    headers = (check.headers if check else None) or {}
    return {
        "headers_text": "\n".join(f"{name}: {text}" for name, text in headers.items()),
        "secret_names": await StoredSecretCoreService.names_for(
            db, actor_is_admin=current_user.role == UserRole.ADMIN
        ),
    }

