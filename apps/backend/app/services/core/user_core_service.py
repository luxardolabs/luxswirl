"""
User Service - handles user CRUD operations and management.
"""

from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DuplicateResourceException,
    LastActiveAdminException,
    UserNotFoundException,
    ValidationException,
)
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.user_crud import UserCRUD
from app.db import settle
from app.models.enum_model import UserRole
from app.models.user_model import User
from app.schemas.user_schema import (
    UserCreate,
    UserResponse,
    UserStatsResponse,
    UserUpdate,
)
from app.services.core._acting_user import (
    is_active_admin,
    require_active_admin,
    require_active_user,
)
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.user")

# What a user may change of their own account; the rest is an admin's.
_OWN_FIELDS = frozenset({"full_name"})


class UserCoreService:
    """Service for user management operations."""

    def __init__(self) -> None:
        """Initialize user service."""
        self.auth_service = AuthCoreService()

    @spanned()
    async def create_user(
        self, db: AsyncSession, user_data: UserCreate, created_by: str | None = None
    ) -> UserResponse:
        """
        Create a new user.

        Args:
            db: Database session
            user_data: User creation data
            created_by: Username of admin creating this user

        Returns:
            Created User object

        Raises:
            ValidationException: The password does not meet the policy.
            DuplicateResourceException: The username is taken.
        """
        # A username that reads as a taken one (it differs only in case) is taken.
        if await UserCRUD.username_taken_ignoring_case(db, user_data.username):
            raise DuplicateResourceException(
                f"Username '{user_data.username}' already exists"
            )

        # Validate password complexity
        valid, error_message = await self.auth_service.validate_password_complexity(
            db, user_data.password
        )
        if not valid:
            raise ValidationException(error_message)

        # Hash password
        password_hash = await self.auth_service.hash_password_threaded(
            user_data.password
        )

        # Create user
        user = User(
            username=user_data.username,
            password_hash=password_hash,
            role=user_data.role,
            full_name=user_data.full_name,
            is_active=user_data.is_active,
            must_change_password=user_data.must_change_password,
            created_by=created_by,
        )

        try:
            # A savepoint, so a duplicate rolls back only this insert: callers
            # turn the error into a form error and the request's session is
            # still committed afterwards.
            user = await UserCRUD.add_user(db, user)
            logger.info(
                "Created user",
                extra={
                    "username": user.username,
                    "user_id": str(user.id),
                    "role": user.role,
                    "created_by": created_by or "system",
                },
            )
            return UserResponse.model_validate(user)
        except IntegrityError as e:
            record_exception_in_span(e)
            # The database's own text is not repeated: it carries the row's
            # values, the password hash among them.
            if "username" in str(e):
                raise DuplicateResourceException(
                    f"Username '{user_data.username}' already exists"
                ) from e
            raise ValidationException("The user could not be created") from e

    @spanned()
    async def get_user(self, db: AsyncSession, user_id: UUID) -> UserResponse | None:
        """The user as the web seam holds it — a DTO, not the ORM row.

        A change reads the row itself, locked (`UserCRUD.get_by_id_for_update`).
        """
        user = await self.get_user_by_id(db, user_id)
        return UserResponse.model_validate(user) if user else None

    @staticmethod
    @spanned()
    async def is_active_editor(db: AsyncSession, user_id: UUID | None) -> bool:
        """Whether `user_id` is, right now, an active editor or admin."""
        if user_id is None:
            return False
        role = await UserCRUD.active_role(db, user_id)
        return role in (UserRole.EDITOR, UserRole.ADMIN)

    @staticmethod
    @spanned()
    async def is_active_admin(db: AsyncSession, user_id: UUID | None) -> bool:
        """Whether `user_id` is, right now, an active admin (a job's owner, say)."""
        return await is_active_admin(db, user_id)

    @staticmethod
    @spanned()
    async def require_active_admin(db: AsyncSession, actor_id: UUID) -> None:
        """Refuse unless `actor_id` is, now, an active admin.

        Raises:
            AuthorizationException: The actor is not an active admin.
        """
        await require_active_admin(db, actor_id)

    @spanned()
    async def get_user_by_id(self, db: AsyncSession, user_id: UUID) -> User | None:
        """
        Get user by ID.

        Args:
            db: Database session
            user_id: User UUID

        Returns:
            User object or None
        """
        return await UserCRUD.get_by_id(db, user_id)

    @spanned()
    async def list_users(
        self,
        db: AsyncSession,
        skip: int = 0,
        limit: int = 100,
        role: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
    ) -> tuple[list[UserResponse], int]:
        """
        List users with optional filtering and pagination.

        Args:
            db: Database session
            skip: Number of records to skip
            limit: Maximum number of records to return
            role: Filter by role
            is_active: Filter by active status
            search: Search in username, email, or full_name

        Returns:
            Tuple of (users list, total count)
        """
        users, total = await UserCRUD.list_paginated(
            db,
            skip=skip,
            limit=limit,
            role=role,
            is_active=is_active,
            search=search,
        )
        return [UserResponse.model_validate(u) for u in users], total

    @spanned()
    async def update_user(
        self,
        db: AsyncSession,
        user_id: UUID,
        user_data: UserUpdate,
        *,
        actor_id: UUID,
    ) -> UserResponse:
        """
        Update user information: an admin any user's, a user their own name.

        Args:
            db: Database session
            user_id: User UUID
            user_data: User update data
            actor_id: Who asks

        Returns:
            Updated User object

        Raises:
            AuthorizationException: The actor is no active admin, and asks for
                more than their own name.
            UserNotFoundException: No user has the id.
            LastActiveAdminException: The change leaves no active admin.
        """
        update_data = user_data.model_dump(exclude_unset=True)
        if actor_id == user_id and update_data.keys() <= _OWN_FIELDS:
            await require_active_user(db, actor_id)
        else:
            await require_active_admin(db, actor_id)
        stays_active_admin = (
            update_data.get("role", UserRole.ADMIN) == UserRole.ADMIN
            and update_data.get("is_active", True) is True
        )
        if not stays_active_admin:
            await UserCRUD.hold_admin_removal(db)
        # Locked and read again: a disable that meets an enable of the same user
        # waits for it, and is judged (and written) on what it stored.
        user = await UserCRUD.get_by_id_for_update(db, user_id)
        if not user:
            raise UserNotFoundException(user_id)
        # A change to one's own account can end or alter what let the request in.
        await settle(db, user_id)

        # Track if role is changing (security: invalidate sessions on privilege escalation)
        original_role = user.role
        new_role = update_data.get("role", original_role)
        disabled = user.is_active and update_data.get("is_active") is False

        if not stays_active_admin:
            await self._assert_an_active_admin_remains(db, user)

        # The sessions and tokens go before any field is set, so a refusal on the way
        # leaves no changed user behind for the session's commit to write.
        # Security: If role changed, invalidate all sessions to prevent session fixation
        # User must re-login to get session with new privileges
        if new_role != original_role:
            session_count = await self.auth_service.logout_all_sessions(
                db, user_id, actor_id=actor_id
            )
            logger.warning(
                "Role changed for user - sessions invalidated, must re-login",
                extra={
                    "username": user.username,
                    "user_id": str(user.id),
                    "from_role": original_role,
                    "to_role": new_role,
                    "session_count": session_count,
                },
            )

        # Security: a disable ends every session and API token of the user, so turning
        # the account back on revives none of them (a stolen cookie or token included).
        if disabled:
            session_count = await self.auth_service.logout_all_sessions(
                db, user_id, actor_id=actor_id
            )
            await ApiTokenCoreService.revoke_all_for_user(
                db, user_id, "user_deactivated", actor_id=actor_id
            )
            logger.warning(
                "User deactivated - sessions and API tokens ended",
                extra={
                    "username": user.username,
                    "user_id": str(user.id),
                    "session_count": session_count,
                },
            )

        for field, value in update_data.items():
            setattr(user, field, value)

        try:
            user = await UserCRUD.save_user_in_savepoint(db, user)
            logger.info(
                "Updated user",
                extra={"username": user.username, "user_id": str(user_id)},
            )
            return UserResponse.model_validate(user)
        except IntegrityError as e:
            record_exception_in_span(e)
            raise ValidationException("The user could not be updated") from e

    @staticmethod
    @spanned()
    async def _assert_an_active_admin_remains(db: AsyncSession, user: User) -> None:
        """Refuse to stop `user` being an active admin when no other is left to sign
        in and manage users. The caller holds `UserCRUD.hold_admin_removal`.

        Raises:
            LastActiveAdminException: `user` is the last active admin and would
                stop being one.
        """
        if user.role != UserRole.ADMIN or not user.is_active:
            return
        if await UserCRUD.count_other_active_admins(db, user.id) == 0:
            raise LastActiveAdminException(
                "Cannot remove the last active admin: make another user an "
                "active admin first"
            )

    @spanned()
    async def delete_user(
        self, db: AsyncSession, user_id: UUID, *, actor_id: UUID
    ) -> bool:
        """
        Delete user, for an admin.

        Args:
            db: Database session
            user_id: User UUID
            actor_id: Who asks; no one deletes their own account

        Returns:
            True if user was deleted

        Raises:
            AuthorizationException: The actor is not an active admin.
            ValidationException: The user is the one asking.
            UserNotFoundException: No user has the id.
            LastActiveAdminException: The user is the last active admin.
        """
        await require_active_admin(db, actor_id)
        if actor_id == user_id:
            raise ValidationException("Cannot delete your own account")
        await UserCRUD.hold_admin_removal(db)
        user = await UserCRUD.get_by_id_for_update(db, user_id)
        if not user:
            raise UserNotFoundException(user_id)

        await self._assert_an_active_admin_remains(db, user)

        # Delete user (cascade will delete sessions)
        await UserCRUD.delete_user(db, user)

        logger.info(
            "Deleted user",
            extra={"username": user.username, "user_id": str(user_id)},
        )
        return True

    @spanned()
    async def get_user_stats(self, db: AsyncSession) -> UserStatsResponse:
        """
        Get user statistics.

        Args:
            db: Database session

        Returns:
            UserStatsResponse with counts by role and status
        """
        total_users = await UserCRUD.count_total(db)
        active_users = await UserCRUD.count_active(db)
        admin_count = await UserCRUD.count_by_role(db, "admin")
        editor_count = await UserCRUD.count_by_role(db, "editor")
        viewer_count = await UserCRUD.count_by_role(db, "viewer")
        locked_accounts = await UserCRUD.count_locked(db)

        return UserStatsResponse(
            total_users=total_users,
            active_users=active_users,
            admin_count=admin_count,
            editor_count=editor_count,
            viewer_count=viewer_count,
            locked_accounts=locked_accounts,
        )

    @spanned()
    async def unlock_user(
        self, db: AsyncSession, user_id: UUID, *, actor_id: UUID
    ) -> UserResponse:
        """
        Unlock a locked user account, for an admin.

        Args:
            db: Database session
            user_id: User UUID
            actor_id: Who asks

        Returns:
            Updated User object

        Raises:
            AuthorizationException: The actor is not an active admin.
            UserNotFoundException: No user has the id.
        """
        await require_active_admin(db, actor_id)
        # Read fresh and row-locked: a sign-in that is locking the account holds
        # the row, so this waits for its commit and clears the lock it wrote. A
        # plain read saw `locked_until` as None, and the flush, writing only what
        # changed from that read, left the lock standing.
        user = await UserCRUD.get_by_id_for_update(db, user_id)
        if not user:
            raise UserNotFoundException(user_id)

        user.locked_until = None
        user.failed_login_attempts = 0

        user = await UserCRUD.save_user(db, user)

        logger.info(
            "Unlocked user",
            extra={"username": user.username, "user_id": str(user_id)},
        )
        return UserResponse.model_validate(user)

    @staticmethod
    @spanned()
    async def get_active_user_count(db: AsyncSession) -> int:
        """
        Get count of active users.

        Args:
            db: Database session

        Returns:
            Number of active users
        """
        return await UserCRUD.count_active(db)
