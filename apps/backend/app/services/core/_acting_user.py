"""Whether the user a change is made for may make it, as they are stored now.

Each reads in the caller's transaction, before the caller writes. `UserCoreService`,
`AuthCoreService` and `ApiTokenCoreService` all ask here: the first two are built on the
last, so none of them could ask another.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthorizationException
from app.crud.user_crud import UserCRUD
from app.models.enum_model import UserRole


async def is_active_admin(db: AsyncSession, user_id: UUID | None) -> bool:
    """Whether `user_id` is, right now, an active admin."""
    if user_id is None:
        return False
    return await UserCRUD.active_role(db, user_id) == UserRole.ADMIN


async def require_active_admin(db: AsyncSession, actor_id: UUID) -> None:
    """Refuse unless `actor_id` is, now, an active admin.

    Raises:
        AuthorizationException: The actor is not an active admin.
    """
    if not await is_active_admin(db, actor_id):
        raise AuthorizationException("Admin access required")


async def require_active_user(db: AsyncSession, user_id: UUID) -> None:
    """Refuse unless `user_id` is, now, an active user.

    Raises:
        AuthorizationException: There is no such user, or the account is disabled.
    """
    if await UserCRUD.active_role(db, user_id) is None:
        raise AuthorizationException("This account is not active")


async def require_self_or_active_admin(
    db: AsyncSession, actor_id: UUID, user_id: UUID
) -> None:
    """Refuse a change to `user_id` by anyone but that user or an active admin.

    Raises:
        AuthorizationException: The actor is another user, and no active admin.
    """
    if actor_id != user_id:
        await require_active_admin(db, actor_id)
