"""
Refused future result CRUD - the ids of an agent's results refused as stamped
ahead, kept so each is counted once.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import String, delete, literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.refused_future_result_model import RefusedFutureResult

# Rows a single insert carries: three parameters each, well under the driver's
# 32,767 a statement.
_ROWS_PER_INSERT = 5000


class RefusedFutureResultCRUD:
    """Database queries for refused future results."""

    @staticmethod
    async def add(
        db: AsyncSession,
        agent_id: UUID,
        result_ids: Collection[UUID],
        refused_at: datetime,
    ) -> int:
        """Keep `result_ids` as refused at `refused_at`; how many were new.

        An id the agent already has here is skipped (ON CONFLICT DO NOTHING),
        so a report sent again adds none. The ids go in sorted, so two
        reports adding overlapping ids wait on each other in one order,
        never in a cycle.
        """
        ordered = sorted(set(result_ids))
        added = 0
        for start in range(0, len(ordered), _ROWS_PER_INSERT):
            rows = [
                {"agent_id": agent_id, "result_id": result_id, "refused_at": refused_at}
                for result_id in ordered[start : start + _ROWS_PER_INSERT]
            ]
            inserted = await db.execute(
                insert(RefusedFutureResult)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["agent_id", "result_id"])
                .returning(RefusedFutureResult.result_id)
            )
            added += len(inserted.all())
        return added

    @staticmethod
    async def purge_batch_before(db: AsyncSession, cutoff: datetime, limit: int) -> int:
        """Delete at most `limit` of the ids refused before `cutoff`, oldest
        first; how many were deleted. Bounded, so each batch finishes well
        inside the statement timeout however many ids are waiting."""
        # By row address (ctid): the batch is found on the refused_at index
        # and deleted by a TID scan, never a pass over the whole table.
        row_address = literal_column("ctid", String())
        doomed = (
            select(row_address)
            .select_from(RefusedFutureResult)
            .where(RefusedFutureResult.refused_at < cutoff)
            .order_by(RefusedFutureResult.refused_at)
            .limit(limit)
        )
        result = await db.execute(
            delete(RefusedFutureResult)
            .where(row_address.in_(doomed))
            .returning(RefusedFutureResult.result_id)
        )
        return len(result.all())
