"""CRUD for maintenance_jobs — backend-internal intent rows for cascading mutations."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.datetime_utils import utc_now
from app.models.enum_model import MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob


class MaintenanceJobCRUD:
    @staticmethod
    async def get_by_id(db: AsyncSession, job_id: UUID) -> MaintenanceJob | None:
        """The job without its params, so its status reads under any key.

        Read as stored (`populate_existing`): a status a write in this session
        refused, or another transaction changed, is never answered from the
        session's earlier copy.
        """
        result = await db.execute(
            select(MaintenanceJob)
            .options(defer(MaintenanceJob.params))
            .where(MaintenanceJob.id == job_id)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_inflight_for_target(
        db: AsyncSession, kind: str, target_id: UUID
    ) -> MaintenanceJob | None:
        """Return the queued/running job for (kind, target_id), if any, without its params."""
        result = await db.execute(
            select(MaintenanceJob)
            .options(defer(MaintenanceJob.params))
            .where(
                and_(
                    MaintenanceJob.kind == kind,
                    MaintenanceJob.target_id == target_id,
                    MaintenanceJob.status.in_(
                        [
                            MaintenanceJobStatus.QUEUED.value,
                            MaintenanceJobStatus.RUNNING.value,
                        ]
                    ),
                )
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_params(db: AsyncSession, job_id: UUID) -> dict[str, Any] | None:
        """The job's params, decrypted (None if the job is gone)."""
        return await db.scalar(
            select(MaintenanceJob.params).where(MaintenanceJob.id == job_id)
        )

    @staticmethod
    async def insert(
        db: AsyncSession,
        *,
        kind: str,
        target_id: UUID | None,
        params: dict[str, Any] | None,
        owner_id: UUID | None,
    ) -> MaintenanceJob | None:
        """Insert a queued job idempotently.

        ON CONFLICT DO NOTHING on the partial unique index
        ``(kind, target_id) WHERE status IN ('queued', 'running')`` — the DB
        enforces "at most one inflight job per target", so a double-click or a
        race is a no-op. Returns the inserted row, or None if one already existed.
        """
        stmt = (
            pg_insert(MaintenanceJob)
            .values(
                kind=kind,
                target_id=target_id,
                params=params or {},
                owner_id=owner_id,
                status=MaintenanceJobStatus.QUEUED.value,
            )
            .on_conflict_do_nothing(
                index_elements=["kind", "target_id"],
                index_where=text("status IN ('queued', 'running')"),
            )
            .returning(MaintenanceJob)
        )
        result = await db.execute(stmt)
        return result.scalars().one_or_none()

    @staticmethod
    async def claim_next(db: AsyncSession) -> UUID | None:
        """Atomically claim the oldest queued row via FOR UPDATE SKIP LOCKED: its id.

        Only the id is read, so the lock is taken whatever the params hold;
        `mark_running` reads them, and a row the configured key cannot read
        fails there, rolling the claim back so the job stays queued. Caller is
        responsible for marking running + committing in the same transaction so
        no other worker can claim the row in parallel.
        """
        result = await db.execute(
            select(MaintenanceJob.id)
            .where(MaintenanceJob.status == MaintenanceJobStatus.QUEUED.value)
            .order_by(MaintenanceJob.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def mark_running(db: AsyncSession, job_id: UUID) -> MaintenanceJob | None:
        """Mark the job running; the updated row (None if it is gone)."""
        return await db.scalar(
            update(MaintenanceJob)
            .where(MaintenanceJob.id == job_id)
            .values(
                status=MaintenanceJobStatus.RUNNING.value,
                started_at=utc_now(),
            )
            .returning(MaintenanceJob)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def mark_shared(db: AsyncSession, job_id: UUID) -> bool:
        """Mark the in-flight job as handed to another request; whether it was.

        False when the job is no longer queued or running (it ended, or was
        cancelled, since it was read), so the caller queues a job of its own.
        A cancel by the owner alone (`cancel_queued(..., owner_alone=True)`)
        matches only an unshared row, so the two never both win.
        """
        marked = await db.scalar(
            update(MaintenanceJob)
            .where(
                MaintenanceJob.id == job_id,
                MaintenanceJob.status.in_(
                    [
                        MaintenanceJobStatus.QUEUED.value,
                        MaintenanceJobStatus.RUNNING.value,
                    ]
                ),
            )
            .values(shared=True)
            .returning(MaintenanceJob.id)
        )
        return marked is not None

    @staticmethod
    async def cancel_queued(
        db: AsyncSession, job_id: UUID, error: str, *, owner_alone: bool
    ) -> MaintenanceJob | None:
        """Fail the job with `error` if it is still queued: the row, else None.

        One conditional UPDATE (`WHERE status = 'queued'`). A claim holding the
        row (`claim_next`'s FOR UPDATE) makes it wait, and once the claim commits
        the row reads running and is left alone; a cancel holding the row makes
        the claim skip it, and once the cancel commits it is never queued again.
        So the cancel and the claim never both win. With `owner_alone` (an
        owner's cancel, no admin's) it matches only a job no other request was
        handed (`shared` false), atomically against `mark_shared`.
        """
        conditions = [
            MaintenanceJob.id == job_id,
            MaintenanceJob.status == MaintenanceJobStatus.QUEUED.value,
        ]
        if owner_alone:
            conditions.append(MaintenanceJob.shared.is_(False))
        return await db.scalar(
            update(MaintenanceJob)
            .where(*conditions)
            .values(
                status=MaintenanceJobStatus.FAILED.value,
                error=error,
                completed_at=utc_now(),
            )
            .returning(MaintenanceJob)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def mark_done(db: AsyncSession, job_id: UUID) -> None:
        await db.execute(
            update(MaintenanceJob)
            .where(MaintenanceJob.id == job_id)
            .values(
                status=MaintenanceJobStatus.DONE.value,
                completed_at=utc_now(),
            )
        )

    @staticmethod
    async def mark_failed(db: AsyncSession, job_id: UUID, error: str) -> None:
        await db.execute(
            update(MaintenanceJob)
            .where(MaintenanceJob.id == job_id)
            .values(
                status=MaintenanceJobStatus.FAILED.value,
                error=error[:2000],
                completed_at=utc_now(),
            )
        )

    @staticmethod
    async def update_progress(
        db: AsyncSession, job_id: UUID, progress: dict[str, Any]
    ) -> None:
        await db.execute(
            update(MaintenanceJob)
            .where(MaintenanceJob.id == job_id)
            .values(progress=progress)
        )

    @staticmethod
    async def mark_interrupted_on_restart(db: AsyncSession) -> int:
        """Mark any rows left in 'running' state as failed.

        Called at worker startup. The previous process was killed mid-cascade;
        we can't recover partial state safely, so the user has to re-run.
        """
        result = await db.execute(
            update(MaintenanceJob)
            .where(MaintenanceJob.status == MaintenanceJobStatus.RUNNING.value)
            .values(
                status=MaintenanceJobStatus.FAILED.value,
                error="Interrupted by process restart",
                completed_at=utc_now(),
            )
        )
        return result.rowcount or 0  # type: ignore[attr-defined]

    @staticmethod
    async def delete_old_terminal(db: AsyncSession, cutoff: datetime) -> int:
        """Periodic cleanup hook — delete terminal rows older than cutoff."""
        result = await db.execute(
            delete(MaintenanceJob).where(
                and_(
                    or_(
                        MaintenanceJob.status == MaintenanceJobStatus.DONE.value,
                        MaintenanceJob.status == MaintenanceJobStatus.FAILED.value,
                    ),
                    MaintenanceJob.completed_at < cutoff,
                )
            )
        )
        return result.rowcount or 0  # type: ignore[attr-defined]
