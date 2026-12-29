"""
Session CRUD - database queries for user sessions.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.models.session_model import Session


class SessionCRUD:
    """Database queries for user sessions."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_session(db: AsyncSession, session: Session) -> Session:
        db.add(session)
        await db.flush()
        await db.refresh(session)
        return session

    @staticmethod
    async def stamp(db: AsyncSession, session_id: UUID, at: datetime) -> bool:
        """Record the session's last activity; whether the session is still there. Its
        row is then held to the transaction's end, so nobody ends it before that."""
        stamped = await db.scalar(
            update(Session)
            .where(Session.id == session_id)
            .values(last_activity_at=at)
            .returning(Session.id)
            .execution_options(synchronize_session=False)
        )
        return stamped is not None

    @staticmethod
    async def delete_session(db: AsyncSession, session: Session) -> None:
        await db.delete(session)

    @staticmethod
    async def delete_expired_before(db: AsyncSession, cutoff: datetime) -> int:
        """Delete sessions with expires_at older than cutoff; the number deleted."""
        result = await db.execute(
            delete(Session).where(Session.expires_at < cutoff).returning(Session.id)
        )
        return len(result.all())

    @staticmethod
    async def get_by_token_hash(db: AsyncSession, token_hash: str) -> Session | None:
        """Look up session by hashed token."""
        result = await db.execute(
            select(Session).where(Session.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_token_hash_locked(
        db: AsyncSession, token_hash: str, *, lock_wait_ms: int
    ) -> Session | None:
        """The session, row-locked until the transaction ends. A request that
        still runs on it may hold the row: the wait for it is at most
        `lock_wait_ms` (PostgreSQL lock_not_available past it), for this read
        alone, and the savepoint keeps the transaction usable after a refusal."""
        async with db.begin_nested():
            await db.execute(
                select(func.set_config("lock_timeout", f"{lock_wait_ms}ms", True))
            )
            result = await db.execute(
                select(Session)
                .where(Session.token_hash == token_hash)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            session = result.scalar_one_or_none()
            await db.execute(text("SET LOCAL lock_timeout = DEFAULT"))
        return session

    @staticmethod
    async def list_active_for_user(db: AsyncSession, user_id: UUID) -> list[Session]:
        """All non-expired sessions for a user, newest activity first."""
        result = await db.execute(
            select(Session)
            .where(Session.user_id == user_id)
            .where(Session.expires_at > utc_now())
            .order_by(Session.last_activity_at.desc())
        )
        return list(result.scalars().all())

    @staticmethod
    async def delete_expired(db: AsyncSession) -> int:
        """Delete every session with expires_at <= now; the number deleted."""
        result = await db.execute(
            delete(Session).where(Session.expires_at <= utc_now()).returning(Session.id)
        )
        return len(result.all())

    @staticmethod
    async def delete_active_for_user(db: AsyncSession, user_id: UUID) -> int:
        """Delete a user's non-expired sessions; the number deleted."""
        result = await db.execute(
            delete(Session)
            .where(Session.user_id == user_id)
            .where(Session.expires_at > utc_now())
            .returning(Session.id)
        )
        return len(result.all())
