"""The admin a test's change is asked by, where the test is about the change."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.factories import make_user


async def an_admin(db: AsyncSession) -> UUID:
    """The id of a new active admin, stored in `db`'s transaction."""
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    return admin.id
