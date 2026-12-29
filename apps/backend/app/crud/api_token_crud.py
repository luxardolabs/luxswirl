"""
API token CRUD - database queries for users' admin-API tokens.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.api_token_model import ApiToken
from app.models.enum_model import UserRole
from app.models.user_model import User

# The first key of the two-key advisory lock that keeps one user's token creates
# one at a time (the second is the user id's hashtext); any constant no other
# lock class uses works.
_API_TOKEN_LOCK_CLASS = 1_826_301_564


class ApiTokenCRUD:
    """Database queries for API tokens."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_token(db: AsyncSession, token: ApiToken) -> ApiToken:
        db.add(token)
        await db.flush()
        await db.refresh(token)
        return token

    @staticmethod
    async def mark_used(db: AsyncSession, token: ApiToken, at: datetime) -> None:
        token.last_used_at = at
        await db.flush()

    @staticmethod
    async def mark_revoked(db: AsyncSession, token: ApiToken, at: datetime) -> None:
        token.revoked_at = at
        await db.flush()

    @staticmethod
    async def revoke_all_for_user(db: AsyncSession, user_id: UUID, at: datetime) -> int:
        """Revoke every unrevoked token of `user_id`; the number revoked."""
        result = await db.execute(
            update(ApiToken)
            .where(ApiToken.user_id == user_id)
            .where(ApiToken.revoked_at.is_(None))
            .values(revoked_at=at)
            .returning(ApiToken.id)
        )
        return len(result.all())

    @staticmethod
    async def hold_creates(db: AsyncSession, user_id: UUID) -> None:
        """Keep `user_id`'s token creates one at a time until the transaction ends."""
        await db.execute(
            select(
                func.pg_advisory_xact_lock(
                    _API_TOKEN_LOCK_CLASS, func.hashtext(str(user_id))
                )
            )
        )

    # ── Reads ─────────────────────────────────────────────────────────────────

    @staticmethod
    async def get_by_hash(db: AsyncSession, token_hash: str) -> ApiToken | None:
        result = await db.execute(
            select(ApiToken).where(ApiToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_id(db: AsyncSession, token_id: UUID) -> ApiToken | None:
        return await db.get(ApiToken, token_id)

    @staticmethod
    async def is_live(
        db: AsyncSession, token_id: UUID, user_id: UUID, now: datetime
    ) -> bool:
        """Whether the user's token is neither revoked nor expired at `now`."""
        live = await db.scalar(
            select(ApiToken.id)
            .where(ApiToken.id == token_id, ApiToken.user_id == user_id)
            .where(ApiToken.revoked_at.is_(None))
            .where(or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now))
        )
        return live is not None

    @staticmethod
    async def live_role(
        db: AsyncSession, token_id: UUID, now: datetime
    ) -> UserRole | None:
        """The role the token acts with as stored now; None when it signs nobody in
        (`ApiTokenCoreService.authenticate`). Columns, not rows: a session keeps the
        values of a row it has already loaded."""
        role: UserRole | None = await db.scalar(
            select(User.role)
            .join(ApiToken, ApiToken.user_id == User.id)
            .where(ApiToken.id == token_id, ApiToken.revoked_at.is_(None))
            .where(or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now))
            .where(User.is_active.is_(True), User.must_change_password.is_(False))
        )
        return role

    @staticmethod
    async def count_live_for_user(
        db: AsyncSession, user_id: UUID, now: datetime
    ) -> int:
        """How many of a user's tokens are neither revoked nor expired at `now`."""
        result = await db.execute(
            select(func.count(ApiToken.id))
            .where(ApiToken.user_id == user_id)
            .where(ApiToken.revoked_at.is_(None))
            .where(or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now))
        )
        return result.scalar_one()

    @staticmethod
    async def list_unrevoked_for_user(
        db: AsyncSession, user_id: UUID
    ) -> list[ApiToken]:
        """A user's tokens that are not revoked (expired ones included), newest first."""
        result = await db.execute(
            select(ApiToken)
            .where(ApiToken.user_id == user_id)
            .where(ApiToken.revoked_at.is_(None))
            .order_by(ApiToken.created_at.desc())
        )
        return list(result.scalars().all())
