"""
CheckArtifact CRUD - database queries for check artifacts (screenshots, logs, traces).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.check_artifact_model import CheckArtifact


async def _delete_counted(db: AsyncSession, criteria: ColumnElement[bool]) -> int:
    """Delete the matching artifacts and return how many went.

    Counts the ids DELETE ... RETURNING hands back, so the count is typed rather
    than the driver's untyped `rowcount`. Artifacts are retention-bounded, so the
    id list stays small.
    """
    result = await db.execute(
        delete(CheckArtifact).where(criteria).returning(CheckArtifact.id)
    )
    return len(result.scalars().all())


class ArtifactCRUD:
    """Database queries for check artifacts."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_artifact(db: AsyncSession, artifact: CheckArtifact) -> CheckArtifact:
        db.add(artifact)
        await db.flush()
        await db.refresh(artifact)
        return artifact

    @staticmethod
    async def delete_older_than(db: AsyncSession, cutoff: datetime) -> int:
        """Delete artifacts created before cutoff. Returns how many were deleted."""
        return await _delete_counted(db, CheckArtifact.created_at < cutoff)

    @staticmethod
    async def get_by_id(db: AsyncSession, artifact_id: UUID) -> CheckArtifact | None:
        result = await db.execute(
            select(CheckArtifact).where(CheckArtifact.id == artifact_id)
        )
        return result.scalar_one_or_none()
