"""
Pending write CRUD - what a session has changed and not yet written.
"""

from sqlalchemy.ext.asyncio import AsyncSession


class PendingWriteCRUD:
    """The changes every CRUD method leaves for the session's owner to commit."""

    @staticmethod
    async def write(db: AsyncSession) -> None:
        """Write them now, waiting for any row they need, so that the commit has
        nothing left to wait for."""
        await db.flush()
