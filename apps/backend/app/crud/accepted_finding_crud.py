"""
Accepted finding CRUD - the findings of the Alerting page left as they are on purpose.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accepted_finding_model import AcceptedFinding
from app.models.enum_model import AlertingFinding


class AcceptedFindingCRUD:
    """Database queries for accepted findings."""

    @staticmethod
    async def all(db: AsyncSession, *, lock: bool = False) -> list[AcceptedFinding]:
        """Every one, the first accepted first; their rows held with `lock`."""
        query = select(AcceptedFinding).order_by(
            AcceptedFinding.accepted_at, AcceptedFinding.id
        )
        if lock:
            query = query.with_for_update()
        # unbounded-reads: one row at most for each member of an enum
        return list((await db.scalars(query)).all())

    @staticmethod
    async def put(
        db: AsyncSession,
        finding: AlertingFinding,
        *,
        check_ids: Collection[UUID],
        accepted_by: str,
        accepted_at: datetime,
    ) -> None:
        """Accept it, in place of an earlier time."""
        said = {
            "check_ids": list(check_ids),
            "accepted_by": accepted_by,
            "accepted_at": accepted_at,
        }
        await db.execute(
            insert(AcceptedFinding)
            .values(finding=finding, **said)
            .on_conflict_do_update(index_elements=["finding"], set_=said)
        )

    @staticmethod
    async def delete(db: AsyncSession, findings: Collection[AlertingFinding]) -> int:
        """Forget these; how many there were."""
        gone = await db.scalars(
            delete(AcceptedFinding)
            .where(AcceptedFinding.finding.in_(list(findings)))
            .returning(AcceptedFinding.id)
        )
        return len(gone.all())
