"""
CRUD operations for scheduler models.
"""

from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import SchedulerExecutionStatus
from app.models.scheduler_model import JobConfiguration, JobExecution


class JobExecutionCRUD:
    """CRUD operations for JobExecution model."""

    @staticmethod
    async def create_execution(
        db: AsyncSession,
        *,
        job_key: str,
        job_name: str,
        category: str | None = None,
        started_at: datetime | None = None,
        status: str = "running",
        execution_id: UUID | None = None,
    ) -> JobExecution:
        """
        Create a new job execution record.

        Args:
            db: Database session
            job_key: Job identifier
            job_name: Display name of the job
            category: Job category
            started_at: When execution started (default: now)
            status: Initial status (default: running)
            execution_id: The run's id (default: a new one)

        Returns:
            Created JobExecution
        """
        execution = JobExecution(
            id=execution_id or uuid4(),
            job_key=job_key,
            job_name=job_name,
            category=category,
            started_at=started_at or datetime.now(UTC),
            status=status,
        )
        db.add(execution)
        await db.flush()
        await db.refresh(execution)
        return execution

    @staticmethod
    async def finish(
        db: AsyncSession,
        execution_id: UUID,
        *,
        status: SchedulerExecutionStatus,
        completed_at: datetime,
        duration_seconds: float,
        output: dict[str, Any] | None,
        error_message: str | None,
    ) -> bool:
        """Record how a run ended; False when its outcome is recorded already. One
        marked cut off, having outlived its lease, has none yet: no duration."""
        values: dict[str, Any] = {
            "status": status,
            "completed_at": completed_at,
            "duration_seconds": duration_seconds,
            "error_message": error_message,
        }
        # Named only when there is one: a None would be stored as JSON's null.
        if output is not None:
            values["output"] = output
        result = await db.execute(
            update(JobExecution)
            .where(
                JobExecution.id == execution_id,
                JobExecution.duration_seconds.is_(None),
            )
            .values(**values)
            .returning(JobExecution.id)
            .execution_options(synchronize_session=False)
        )
        return result.first() is not None

    @staticmethod
    async def cut_off(
        db: AsyncSession, execution_id: UUID, error: str, now: datetime
    ) -> None:
        """Fail a run that ended without an outcome, unless one was recorded. It has
        no duration: how long the job takes is not known from it."""
        await db.execute(
            update(JobExecution)
            .where(
                JobExecution.id == execution_id,
                JobExecution.status == SchedulerExecutionStatus.RUNNING,
            )
            .values(
                status=SchedulerExecutionStatus.FAILED,
                error_message=error,
                completed_at=now,
            )
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def cut_off_running(
        db: AsyncSession, job_keys: Collection[str], error: str
    ) -> None:
        """Fail the runs of these jobs still recorded as running. When each ended is
        not known, so it is left unsaid."""
        await db.execute(
            update(JobExecution)
            .where(
                JobExecution.job_key.in_(job_keys),
                JobExecution.status == SchedulerExecutionStatus.RUNNING,
            )
            .values(status=SchedulerExecutionStatus.FAILED, error_message=error)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def cut_off_unleased(db: AsyncSession, error: str, now: datetime) -> None:
        """Fail every run recorded as running whose job no live lease holds (see
        `cut_off_running`)."""
        await db.execute(
            update(JobExecution)
            .where(
                JobExecution.status == SchedulerExecutionStatus.RUNNING,
                ~select(JobConfiguration.id)
                .where(
                    JobConfiguration.job_key == JobExecution.job_key,
                    JobConfiguration.lease_expires_at > now,
                )
                .exists(),
            )
            .values(status=SchedulerExecutionStatus.FAILED, error_message=error)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def mean_durations(
        db: AsyncSession, job_key: str | None = None
    ) -> dict[str, float]:
        """Each job's mean run time in seconds over its recorded runs, in one
        statement; of `job_key` alone when given. A job with none is left out."""
        query = (
            select(JobExecution.job_key, func.avg(JobExecution.duration_seconds))
            .where(JobExecution.duration_seconds.is_not(None))
            .group_by(JobExecution.job_key)
        )
        if job_key is not None:
            query = query.where(JobExecution.job_key == job_key)
        return {key: float(mean) for key, mean in await db.execute(query)}

    @staticmethod
    async def get_by_job_key(
        db: AsyncSession, job_key: str, limit: int = 10
    ) -> list[JobExecution]:
        """Get recent executions for a job."""
        result = await db.execute(
            select(JobExecution)
            .where(JobExecution.job_key == job_key)
            .order_by(JobExecution.started_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    @staticmethod
    async def outputs_since(
        db: AsyncSession, job_keys: Collection[str], since: datetime
    ) -> list[tuple[str, datetime, dict[str, Any]]]:
        """What the runs of these jobs started since then answered, oldest first: each
        one's job, start and output. One with none (still going, or failed) is left
        out."""
        # unbounded-reads: bounded by the window: a job runs at most every half hour
        result = await db.execute(
            select(JobExecution.job_key, JobExecution.started_at, JobExecution.output)
            .where(
                JobExecution.job_key.in_(job_keys),
                JobExecution.started_at >= since,
                JobExecution.output.is_not(None),
            )
            .order_by(JobExecution.started_at)
        )
        # An output may be stored as JSON's null.
        return [
            (job_key, started_at, output)
            for job_key, started_at, output in result
            if output is not None
        ]

    @staticmethod
    async def delete_before(db: AsyncSession, cutoff_date: datetime) -> int:
        """
        Delete job execution records older than cutoff date; one of a run still
        going stays.

        Args:
            db: Database session
            cutoff_date: Delete records started before this date

        Returns:
            Number of deleted records
        """
        result = await db.execute(
            delete(JobExecution).where(
                JobExecution.started_at < cutoff_date,
                JobExecution.status != SchedulerExecutionStatus.RUNNING,
            )
        )
        return int(result.rowcount)  # type: ignore[attr-defined]


class JobConfigurationCRUD:
    """CRUD operations for JobConfiguration model."""

    @staticmethod
    async def get_due_jobs(
        db: AsyncSession, now: datetime, limit: int = 10
    ) -> list[JobConfiguration]:
        """
        Get enabled jobs past next_run_at, not leased, with FOR UPDATE SKIP LOCKED.

        Uses PostgreSQL's SKIP LOCKED for distributed job queue semantics.
        """
        result = await db.execute(
            select(JobConfiguration)
            .where(
                JobConfiguration.enabled.is_(True),
                JobConfiguration.next_run_at <= now,
                JobConfiguration.lease_expires_at.is_(None)
                | (JobConfiguration.lease_expires_at <= now),
            )
            .order_by(JobConfiguration.next_run_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(result.scalars().all())

    @staticmethod
    async def add_all(db: AsyncSession, configs: list[JobConfiguration]) -> None:
        """Insert job configurations (flushed; the session owner commits)."""
        db.add_all(configs)
        await db.flush()

    @staticmethod
    async def save_job(db: AsyncSession, job: JobConfiguration) -> JobConfiguration:
        """Write the session's pending changes; the job, refreshed."""
        await db.flush()
        await db.refresh(job)
        return job

    @staticmethod
    async def count_success(
        db: AsyncSession,
        job: JobConfiguration,
        status: SchedulerExecutionStatus,
        now: datetime,
        next_run_at: datetime | None,
    ) -> None:
        """Count a run that finished, in one statement, and re-read the job.

        It adds to the row as stored, never to what the caller read.
        """
        await db.execute(
            update(JobConfiguration)
            .where(JobConfiguration.id == job.id)
            .values(
                total_runs=JobConfiguration.total_runs + 1,
                retry_count=0,
                last_run_at=now,
                last_status=status,
                next_run_at=next_run_at,
            )
            .execution_options(synchronize_session=False)
        )
        await db.refresh(job)

    @staticmethod
    async def count_failure(
        db: AsyncSession,
        job: JobConfiguration,
        now: datetime,
        *,
        counts_as_retry: bool,
    ) -> None:
        """Count a run that failed, in one statement, and re-read the job (see
        `count_success`). It is the job's last run as one that succeeded is. A manual
        run is no retry."""
        await db.execute(
            update(JobConfiguration)
            .where(JobConfiguration.id == job.id)
            .values(
                failed_runs=JobConfiguration.failed_runs + 1,
                retry_count=JobConfiguration.retry_count + int(counts_as_retry),
                last_run_at=now,
                last_status=SchedulerExecutionStatus.FAILED,
            )
            .execution_options(synchronize_session=False)
        )
        await db.refresh(job)

    @staticmethod
    async def get_by_job_key(db: AsyncSession, job_key: str) -> JobConfiguration | None:
        """Get job config by job_key string."""
        result = await db.execute(
            select(JobConfiguration).where(JobConfiguration.job_key == job_key)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def lock(db: AsyncSession, job_key: str) -> JobConfiguration | None:
        """The job, its row held to the end of the transaction."""
        result = await db.execute(
            select(JobConfiguration)
            .where(JobConfiguration.job_key == job_key)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def set_interval(
        db: AsyncSession, job_key: str, seconds: int, now: datetime
    ) -> None:
        """Give an interval job another interval, if it has not this one: it runs
        next within that long from `now`."""
        await db.execute(
            update(JobConfiguration)
            .where(
                JobConfiguration.job_key == job_key,
                JobConfiguration.interval_seconds != seconds,
            )
            .values(
                interval_seconds=seconds,
                # LEAST passes over a NULL, so a job with no next run gets one, which
                # one that is off never reads.
                next_run_at=func.least(
                    JobConfiguration.next_run_at, now + timedelta(seconds=seconds)
                ),
            )
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def clear_lapsed_leases(db: AsyncSession, now: datetime) -> list[str]:
        """Clear every lease past its end; the keys of the jobs that held them."""
        result = await db.execute(
            update(JobConfiguration)
            .where(JobConfiguration.lease_expires_at <= now)
            .values(lease_token=None, lease_expires_at=None)
            .returning(JobConfiguration.job_key)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_by_job_key_with_lease(
        db: AsyncSession, job_key: str, lease_token: UUID
    ) -> JobConfiguration | None:
        """Verify lease ownership for a job."""
        result = await db.execute(
            select(JobConfiguration).where(
                JobConfiguration.job_key == job_key,
                JobConfiguration.lease_token == lease_token,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def take_lease(
        db: AsyncSession,
        job_key: str,
        lease_token: UUID,
        now: datetime,
        expires_at: datetime,
    ) -> bool:
        """Lease the job to `lease_token` unless a live lease holds it, in one
        statement: of two callers at once, one gets it. False when it is held
        (or no job has the key)."""
        result = await db.execute(
            update(JobConfiguration)
            .where(
                JobConfiguration.job_key == job_key,
                JobConfiguration.lease_expires_at.is_(None)
                | (JobConfiguration.lease_expires_at <= now),
            )
            .values(lease_token=lease_token, lease_expires_at=expires_at)
            .returning(JobConfiguration.id)
        )
        return result.first() is not None

    @staticmethod
    async def release_lease(db: AsyncSession, job_key: str, lease_token: UUID) -> bool:
        """Clear the lease only while `lease_token` still holds it, in one statement.

        A run that outlived its lease may find the job leased again by another worker;
        clearing it by primary key would hand that worker's run to a third. False when
        the lease was no longer this run's."""
        result = await db.execute(
            update(JobConfiguration)
            .where(
                JobConfiguration.job_key == job_key,
                JobConfiguration.lease_token == lease_token,
            )
            .values(lease_token=None, lease_expires_at=None)
            .returning(JobConfiguration.id)
        )
        return result.first() is not None

    @staticmethod
    async def get_all_ordered(db: AsyncSession) -> list[JobConfiguration]:
        """Get all jobs ordered by display_name."""
        # unbounded-reads: the seeded scheduler-job catalogue, all rendered on its page
        result = await db.execute(
            select(JobConfiguration).order_by(JobConfiguration.display_name)
        )
        return list(result.scalars().all())
