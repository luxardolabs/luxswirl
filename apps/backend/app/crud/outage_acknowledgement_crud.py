"""Outage acknowledgement CRUD."""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import any_, cast, delete, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outage_acknowledgement_model import OutageAcknowledgement


class OutageAcknowledgementCRUD:
    """Database operations for outage acknowledgements."""

    @staticmethod
    async def list_of_checks(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> list[OutageAcknowledgement]:
        """Every acknowledgement of an outage of these checks, the first ones first."""
        if not check_ids:
            return []
        ids = cast(list(check_ids), ARRAY(PG_UUID(as_uuid=True)))
        # unbounded-reads: one is a person's click, of the checks one answer lists
        result = await db.execute(
            select(OutageAcknowledgement)
            .where(OutageAcknowledgement.check_id == any_(ids))
            .order_by(OutageAcknowledgement.acknowledged_at)
        )
        return list(result.scalars().all())

    @staticmethod
    async def version(db: AsyncSession) -> tuple[int, datetime | None]:
        """What changes when one is given or taken back: how many there are, and when the
        newest was given."""
        # unbounded-reads: one is a person's click
        result = await db.execute(
            select(func.count(), func.max(OutageAcknowledgement.acknowledged_at))
        )
        count, newest = result.one()
        return count, newest

    @staticmethod
    async def add(
        db: AsyncSession, acknowledgement: OutageAcknowledgement
    ) -> OutageAcknowledgement:
        db.add(acknowledgement)
        await db.flush()
        return acknowledgement

    @staticmethod
    async def delete_by_ids(db: AsyncSession, ids: Collection[UUID]) -> None:
        await db.execute(
            delete(OutageAcknowledgement).where(OutageAcknowledgement.id.in_(ids))
        )
