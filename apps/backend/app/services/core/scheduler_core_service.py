"""
Custom async scheduler service - no external dependencies.

Single-tenant async scheduler for LuxSwirl. Uses the project's logger and
database session patterns.
"""

import asyncio
import random
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import anyio
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    SchedulerJobBusyException,
    SchedulerJobNotFoundException,
)
from app.crud.scheduler_crud import JobConfigurationCRUD, JobExecutionCRUD
from app.db import worker_session
from app.models.enum_model import SchedulerExecutionStatus
from app.models.scheduler_model import JobConfiguration

# Import job functions from cleanup + monitoring core services
from app.schemas.scheduler_schema import (
    SchedulerExecutionResponse,
    SchedulerJobResponse,
    SchedulerRunResult,
)
from app.services.core.cleanup_core_service import (
    cleanup_check_artifacts,
    cleanup_notification_logs,
    cleanup_old_job_executions,
    cleanup_old_sessions,
    cleanup_stale_agents,
)
from app.services.core.heartbeat_core_service import check_heartbeats
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.monitoring_core_service import (
    collect_database_metrics,
    collect_operational_metrics,
)
from app.services.core.silence_alert_core_service import evaluate_silence_alerts
from app.shared.logger import get_logger

logger = get_logger("luxswirl.scheduler")

# How long a stop waits for the jobs it cancelled to end, and then to give the
# leases back: Docker kills the server ten seconds after it asks it to stop.
STOP_JOBS_SECONDS = 2.0
_RELEASE_SECONDS = 1.5

# A lease this process took: the job's key and the token that holds it.
type _Lease = tuple[str, UUID]
# A run of a job, scheduled or by hand.
type _Run = asyncio.Task[None] | asyncio.Task[SchedulerRunResult]


def _readable(error: Exception) -> str:
    """Why a run failed, as its record and every answer about it say: never the
    database statement or a credential. The full error is in the server log."""
    return MaintenanceJobCoreService.readable_error(str(error)) or type(error).__name__


class SchedulerCoreService:
    """Custom async scheduler with PostgreSQL persistence."""

    def __init__(self) -> None:
        self._running = False
        self._task: asyncio.Task[None] | None = None
        # Each lease this process holds, with the run it is for (None until that
        # starts): what a stop gives back.
        self._leases: dict[_Lease, _Run | None] = {}
        # Strong references to the runs, scheduled and by hand. asyncio holds only a
        # WEAK reference to a running task, so a bare `create_task(...)` can be
        # garbage-collected mid-await: the lease stays held until it expires and
        # the job looks dispatched while nothing ran it.
        self._dispatched: set[_Run] = set()
        self.job_functions: dict[str, Callable[..., Coroutine[Any, Any, Any]]] = {}
        self._register_job_functions()

    def _register_job_functions(self) -> None:
        """Register all available job functions."""
        self.job_functions = {
            # Cleanup jobs
            "cleanup_old_job_executions": cleanup_old_job_executions,
            "cleanup_notification_logs": cleanup_notification_logs,
            "cleanup_stale_agents": cleanup_stale_agents,
            "cleanup_check_artifacts": cleanup_check_artifacts,
            "cleanup_old_sessions": cleanup_old_sessions,
            # Monitoring jobs
            "collect_database_metrics": collect_database_metrics,
            "collect_operational_metrics": collect_operational_metrics,
            # Alerting jobs
            "check_heartbeats": check_heartbeats,
            "evaluate_silence_alerts": evaluate_silence_alerts,
        }

    async def start(self) -> None:
        """Start the scheduler."""
        if self._running:
            return

        self._running = True
        self._task = asyncio.create_task(self._scheduler_loop())
        logger.info("Async scheduler started")

    async def stop(self) -> None:
        """Stop the scheduler: end its running jobs and give their leases back, so
        a job cut off here runs again at the next start."""
        self._running = False
        runs: set[asyncio.Task[Any]] = set(self._dispatched)
        if self._task:
            # The loop too: cut off, it dispatches nothing more.
            runs.add(self._task)
            self._task = None
        if runs:
            for run in runs:
                run.cancel()
            # A job's failure while it is cut off is read here, and is no news.
            ended, outlasting = await asyncio.wait(runs, timeout=STOP_JOBS_SECONDS)
            await asyncio.gather(*ended, return_exceptions=True)
            if outlasting:
                logger.warning(
                    "Jobs outlasted the stop; their leases recover them",
                    extra={"jobs": len(outlasting)},
                )
        # What no run gave back itself: cut off before it began. A run that goes on
        # keeps its lease, so no other server starts the job.
        left = [
            lease for lease, run in self._leases.items() if run is None or run.done()
        ]
        if left:
            try:
                async with asyncio.timeout(_RELEASE_SECONDS):
                    for lease in left:
                        await self._give_back(lease)
            except TimeoutError:
                logger.warning("Job leases not given back in time; they lapse")
        logger.info("Async scheduler stopped")

    async def _give_back(self, lease: _Lease) -> None:
        """Release a lease in a transaction of its own: a cut-off run's own
        rolls back."""
        try:
            async with worker_session() as db:
                await JobConfigurationCRUD.release_lease(db, *lease)
        except Exception:
            # The database gone, say: whoever stops the run goes on.
            logger.exception(
                "Job lease not given back; it lapses", extra={"job_key": lease[0]}
            )
        self._leases.pop(lease, None)

    def _keep(self, run: _Run) -> None:
        """Hold a run's task until it ends."""
        self._dispatched.add(run)
        run.add_done_callback(self._dispatched.discard)

    async def _scheduler_loop(self) -> None:
        """Main scheduler loop - runs every 10 seconds."""
        while self._running:
            try:
                await self._process_due_jobs()
                await asyncio.sleep(10)  # Poll every 10 seconds
            except Exception as e:
                logger.exception(
                    "Scheduler loop error", extra={"error_type": type(e).__name__}
                )
                await asyncio.sleep(30)  # Backoff on error

    async def _process_due_jobs(self) -> None:
        """
        Process all jobs that are due to run.

        Uses SELECT FOR UPDATE SKIP LOCKED for distributed locking.
        """
        dispatch: list[_Lease] = []
        async with worker_session() as db:
            now = datetime.now(UTC)

            # Select due jobs with expired or no lease
            jobs = await JobConfigurationCRUD.get_due_jobs(db, now)

            for job in jobs:
                # Acquire lease
                lease_token = uuid4()
                lease_duration = job.max_runtime_seconds * 2
                job.lease_token = lease_token
                job.lease_expires_at = now + timedelta(seconds=lease_duration)
                dispatch.append((job.job_key, lease_token))
            # Before the commit, so a stop that cuts the commit off knows them.
            self._leases.update(dict.fromkeys(dispatch))

        # worker_session commits the leases on clean block exit above. Dispatch
        # only after that — _execute_job opens its own session and re-verifies
        # each lease.
        for lease in dispatch:
            run = asyncio.create_task(self._execute_job(*lease))
            self._leases[lease] = run
            self._keep(run)

    async def _execute_job(self, job_key: str, lease_token: UUID) -> None:
        """Execute a single job; one that is cut off gives its lease back."""
        try:
            await self._run_scheduled(job_key, lease_token)
        except asyncio.CancelledError:
            await self._give_back((job_key, lease_token))
            raise
        finally:
            self._leases.pop((job_key, lease_token), None)

    async def _run_scheduled(self, job_key: str, lease_token: UUID) -> None:
        """Run a job this call holds the lease of, and record the run."""
        async with worker_session() as db:
            # Verify we still hold the lease
            job = await JobConfigurationCRUD.get_by_job_key_with_lease(
                db, job_key, lease_token
            )

            if not job:
                logger.warning("Lost lease for job", extra={"job_key": job_key})
                return

            # Create execution record
            execution = await JobExecutionCRUD.create_execution(
                db,
                job_key=job_key,
                job_name=job.display_name,
                category=job.category,
                started_at=datetime.now(UTC),
                status="running",
            )

            max_runtime_seconds = job.max_runtime_seconds
            # The run's own limit: a TimeoutError the job raises itself (a
            # connect or query timeout) is a failure with a cause, not this.
            deadline = asyncio.timeout(max_runtime_seconds)

            try:
                # Get the function
                function_name = job.function_name

                if function_name in self.job_functions:
                    func = self.job_functions[function_name]
                    async with deadline:
                        result = await func(**(job.parameters or {}))
                else:
                    raise LookupError(f"Function '{function_name}' not found")

                # Success - update execution
                execution.completed_at = datetime.now(UTC)
                execution.duration_seconds = (
                    execution.completed_at - execution.started_at
                ).total_seconds()
                execution.output = result

                # Check if job returned errors - use WARNING status
                errors = result.get("errors") if isinstance(result, dict) else None
                has_errors = False
                if errors is not None:
                    has_errors = (
                        len(errors) > 0 if isinstance(errors, list) else errors > 0
                    )
                final_status = (
                    SchedulerExecutionStatus.WARNING
                    if has_errors
                    else SchedulerExecutionStatus.SUCCESS
                )
                execution.status = final_status

                # Update stats and the next run, and reset the retry count on success
                await JobConfigurationCRUD.count_success(
                    db,
                    job,
                    final_status,
                    datetime.now(UTC),
                    self._calculate_next_run(job),
                )

                logger.info(
                    "Job completed with errors"
                    if has_errors
                    else "Job completed successfully",
                    extra={"job_key": job_key, "duration": execution.duration_seconds},
                )

            except Exception as e:
                # The limit cancelled the job: whatever its cancellation raised
                # (TimeoutError, or an error from its own cleanup) is not the cause.
                if deadline.expired():
                    error = f"Job timed out after {max_runtime_seconds} seconds"
                    logger.warning(
                        "Job timed out", extra={"job_key": job_key, "error": error}
                    )
                else:
                    error = _readable(e)
                    logger.exception(
                        "Job failed",
                        extra={"job_key": job_key, "error_type": type(e).__name__},
                    )
                execution.status = SchedulerExecutionStatus.FAILED
                execution.error_message = error
                execution.completed_at = datetime.now(UTC)
                await self._handle_job_failure(db, job, error)

            finally:
                # Release the lease only if this run still holds it — worker_session
                # commits the whole unit on exit.
                if not await JobConfigurationCRUD.release_lease(
                    db, job_key, lease_token
                ):
                    logger.warning(
                        "Lease taken over during the run", extra={"job_key": job_key}
                    )

    async def _handle_job_failure(
        self, db: AsyncSession, job: JobConfiguration, error: str
    ) -> None:
        """
        Handle job failure with retries.

        Retry behavior:
        - retry_limit = 0: Never auto-disable (infinite retries, critical jobs)
        - retry_limit > 0: Disable after retry_limit consecutive failures
        """
        await JobConfigurationCRUD.count_failure(db, job, counts_as_retry=True)

        # retry_limit = 0 means "never auto-disable" (infinite retries)
        if job.retry_limit == 0 or job.retry_count <= job.retry_limit:
            # Exponential backoff
            backoff = job.backoff_seconds * (2 ** (job.retry_count - 1))
            # Cap backoff at 1 hour for infinite retry jobs
            if job.retry_limit == 0:
                backoff = min(backoff, 3600)
            job.next_run_at = datetime.now(UTC) + timedelta(seconds=backoff)
            logger.info(
                "Job will retry",
                extra={
                    "job_key": job.job_key,
                    "backoff_seconds": backoff,
                    "retry_count": job.retry_count,
                    "retry_limit": job.retry_limit,
                    "error": error,
                },
            )
        else:
            # Max retries exceeded - disable job
            job.enabled = False
            logger.error(
                "Job disabled after max failures",
                extra={
                    "job_key": job.job_key,
                    "retry_limit": job.retry_limit,
                    "error": error,
                },
            )

    def _calculate_next_run(self, job: JobConfiguration) -> datetime | None:
        """
        Calculate the next run time for a job.

        Cron expressions are interpreted in the job's configured timezone,
        then converted to UTC for storage.
        """
        now_utc = datetime.now(UTC)

        if job.trigger_type == "interval":
            # Fixed-rate scheduling: calculate from original scheduled time
            interval = timedelta(seconds=job.interval_seconds or 60)

            # Start from when the job was SUPPOSED to run
            base_time = job.next_run_at or now_utc
            next_run = base_time + interval

            # If we're behind, advance to next valid slot
            while next_run <= now_utc:
                next_run += interval

            # Apply jitter if configured
            if job.jitter_ms > 0:
                jitter = random.randint(-job.jitter_ms, job.jitter_ms) / 1000
                next_run += timedelta(seconds=jitter)

            return next_run

        elif job.trigger_type == "cron":
            # Parse cron expression in LOCAL time, then convert to UTC
            if job.cron_expression:
                local_tz = ZoneInfo(job.timezone or "UTC")
                now_local = now_utc.astimezone(local_tz)

                parts = job.cron_expression.split()
                if len(parts) >= 5:
                    minute, hour, day, month, day_of_week = parts[:5]

                    # Handle hourly jobs (e.g., "30 * * * *")
                    if day == "*" and month == "*" and day_of_week == "*":
                        if minute != "*" and hour == "*":
                            target_minute = int(minute)
                            next_run_local = now_local.replace(
                                minute=target_minute, second=0, microsecond=0
                            )
                            if next_run_local <= now_local:
                                next_run_local += timedelta(hours=1)
                            return next_run_local.astimezone(UTC)

                        # Handle daily jobs (e.g., "0 2 * * *")
                        if minute != "*" and hour != "*":
                            target_hour = int(hour)
                            target_minute = int(minute)
                            next_run_local = now_local.replace(
                                hour=target_hour,
                                minute=target_minute,
                                second=0,
                                microsecond=0,
                            )
                            if next_run_local <= now_local:
                                next_run_local += timedelta(days=1)
                            return next_run_local.astimezone(UTC)

            # Default fallback - run tomorrow at same time
            return now_utc + timedelta(days=1)

        else:
            # Manual jobs don't schedule
            if job.trigger_type == "manual":
                return None
            # Date trigger - disable after running
            job.enabled = False
            return now_utc + timedelta(days=365)

    # =========================================================================
    # Admin API methods
    # =========================================================================

    async def get_all_jobs(self) -> list[SchedulerJobResponse]:
        """Get all job configurations."""
        async with worker_session() as db:
            jobs = await JobConfigurationCRUD.get_all_ordered(db)
            return [SchedulerJobResponse.model_validate(job) for job in jobs]

    async def get_job(self, job_key: str) -> SchedulerJobResponse:
        """One job configuration.

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)
            if not job:
                raise SchedulerJobNotFoundException(job_key)
            return SchedulerJobResponse.model_validate(job)

    async def set_job_enabled(
        self, job_key: str, enabled: bool
    ) -> SchedulerJobResponse:
        """Turn a job on or off; asking twice changes nothing more. A job turned
        back on is scheduled from now, not from a run time that has passed.

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)
            if not job:
                raise SchedulerJobNotFoundException(job_key)
            if job.enabled != enabled:
                job.enabled = enabled
                if enabled:
                    job.next_run_at = self._calculate_next_run(job)
                job = await JobConfigurationCRUD.save_job(db, job)
                logger.info(
                    "Set job enabled", extra={"job_key": job_key, "enabled": enabled}
                )
            return SchedulerJobResponse.model_validate(job)

    async def toggle_job(self, job_key: str) -> SchedulerJobResponse:
        """
        Toggle a job's enabled status, as `set_job_enabled` sets it.

        Args:
            job_key: Job ID to toggle

        Returns:
            The updated job

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)

            if not job:
                raise SchedulerJobNotFoundException(job_key)

            job.enabled = not job.enabled
            if job.enabled:
                job.next_run_at = self._calculate_next_run(job)
            job = await JobConfigurationCRUD.save_job(db, job)

            logger.info(
                "Toggled job", extra={"job_key": job_key, "enabled": job.enabled}
            )
            return SchedulerJobResponse.model_validate(job)

    async def execute_job_synchronously(self, job_key: str) -> SchedulerRunResult:
        """
        Execute a job synchronously (wait for completion).

        Used for manual triggering from admin panel.

        Args:
            job_key: Job ID to run

        Returns:
            The run's outcome; a failed run carries its error. The run is
            recorded either way.

        Raises:
            SchedulerJobNotFoundException: If job not found
            SchedulerJobBusyException: A run of the job (scheduled or by hand)
                holds its lease.
        """
        # A task of its own: a request cut off cancels every await of its own
        # cleanup too, and the run's must finish (its session, its lease).
        run = asyncio.create_task(self._run_by_hand(job_key))
        self._keep(run)
        try:
            return await asyncio.shield(run)
        except asyncio.CancelledError:
            run.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({run})
            raise

    async def _run_by_hand(self, job_key: str) -> SchedulerRunResult:
        """Lease the job, run it and give the lease back, however the run ends."""
        lease_token = await self._lease_for_manual_run(job_key)
        try:
            return await self._run_leased_by_hand(job_key)
        finally:
            await self._give_back((job_key, lease_token))

    async def _lease_for_manual_run(self, job_key: str) -> UUID:
        """Take the job's lease, as the scheduler does for a due job, so no other
        run starts while this one runs; committed before the run begins."""
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)
            if not job:
                raise SchedulerJobNotFoundException(job_key)
            lease_token = uuid4()
            now = datetime.now(UTC)
            expires_at = now + timedelta(seconds=job.max_runtime_seconds * 2)
            if not await JobConfigurationCRUD.take_lease(
                db, job_key, lease_token, now, expires_at
            ):
                raise SchedulerJobBusyException(job_key)
            self._leases[job_key, lease_token] = asyncio.current_task()
            return lease_token

    async def _run_leased_by_hand(self, job_key: str) -> SchedulerRunResult:
        """Run a job this call holds the lease of, and record the run."""
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)

            if not job:
                raise SchedulerJobNotFoundException(job_key)

            logger.info(
                "Synchronously executing job",
                extra={"job_key": job_key, "display_name": job.display_name},
            )

            # Create execution record
            execution = await JobExecutionCRUD.create_execution(
                db,
                job_key=job_key,
                job_name=job.display_name,
                category=job.category,
                started_at=datetime.now(UTC),
                status="running",
            )

            # Read before the savepoint: its rollback expires the job's row.
            max_runtime_seconds = job.max_runtime_seconds
            # The run's own limit: a TimeoutError the job raises itself (a
            # connect or query timeout) is a failure with a cause, not this.
            deadline = asyncio.timeout(max_runtime_seconds)

            # The run and its success bookkeeping share a savepoint: if either
            # fails (the job, or flushing its output), only they roll back, and
            # the failure below is still recorded in a live transaction.
            try:
                async with db.begin_nested():
                    function_name = job.function_name

                    if function_name in self.job_functions:
                        func = self.job_functions[function_name]
                        async with deadline:
                            result = await func(**(job.parameters or {}))
                    else:
                        raise LookupError(f"Function '{function_name}' not found")

                    # Success
                    execution.completed_at = datetime.now(UTC)
                    execution.duration_seconds = (
                        execution.completed_at - execution.started_at
                    ).total_seconds()
                    execution.output = result

                    errors = result.get("errors") if isinstance(result, dict) else None
                    has_errors = False
                    if errors is not None:
                        has_errors = (
                            len(errors) > 0 if isinstance(errors, list) else errors > 0
                        )
                    final_status = (
                        SchedulerExecutionStatus.WARNING
                        if has_errors
                        else SchedulerExecutionStatus.SUCCESS
                    )
                    execution.status = final_status

                    # Update job stats
                    await JobConfigurationCRUD.count_success(
                        db,
                        job,
                        final_status,
                        datetime.now(UTC),
                        self._calculate_next_run(job),
                    )

                    return SchedulerRunResult(
                        status=final_status,
                        execution_id=execution.id,
                        duration_seconds=execution.duration_seconds,
                        job=SchedulerJobResponse.model_validate(job),
                    )

            except Exception as e:
                # The limit cancelled the job: whatever its cancellation raised
                # (TimeoutError, or an error from its own cleanup) is not the cause.
                if deadline.expired():
                    error = f"Job timed out after {max_runtime_seconds} seconds"
                    logger.warning(
                        "Manual job run failed",
                        extra={"job_key": job_key, "error": error},
                    )
                else:
                    error = _readable(e)
                    logger.warning(
                        "Manual job run failed",
                        exc_info=True,
                        extra={"job_key": job_key, "error_type": type(e).__name__},
                    )

            # A failed manual run is RETURNED, not raised: raising rolled back
            # the worker session, so the FAILED execution record and the failed
            # count vanished and the Run button answered a 500 instead of an
            # error toast. The savepoint's rollback expired both rows.
            await JobExecutionCRUD.reload(db, execution)
            execution.status = SchedulerExecutionStatus.FAILED
            execution.error_message = error
            execution.completed_at = datetime.now(UTC)
            execution.duration_seconds = (
                execution.completed_at - execution.started_at
            ).total_seconds()
            await JobConfigurationCRUD.count_failure(db, job, counts_as_retry=False)
            return SchedulerRunResult(
                status=SchedulerExecutionStatus.FAILED,
                execution_id=execution.id,
                duration_seconds=execution.duration_seconds,
                error=error,
                job=SchedulerJobResponse.model_validate(job),
            )

    async def reset_job(self, job_key: str) -> SchedulerJobResponse:
        """
        Reset a job's retry state and re-enable it.

        Args:
            job_key: Job ID to reset

        Returns:
            The updated job

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)

            if not job:
                raise SchedulerJobNotFoundException(job_key)

            old_enabled = job.enabled

            job.retry_count = 0
            job.failed_runs = 0
            job.enabled = True

            # Schedule next run if it was disabled
            if not old_enabled:
                job.next_run_at = self._calculate_next_run(job)

            job = await JobConfigurationCRUD.save_job(db, job)

            logger.info("Job reset", extra={"job_key": job_key})
            return SchedulerJobResponse.model_validate(job)

    async def get_job_history(
        self, job_key: str, limit: int = 50
    ) -> tuple[SchedulerJobResponse, list[SchedulerExecutionResponse]]:
        """
        Get job configuration and execution history.

        Args:
            job_key: Job ID
            limit: Max executions to return

        Returns:
            Tuple of (job, executions)

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)

            if not job:
                raise SchedulerJobNotFoundException(job_key)

            executions = await JobExecutionCRUD.get_by_job_key(db, job_key, limit=limit)
            runs = [SchedulerExecutionResponse.model_validate(ex) for ex in executions]
            # A run recorded before errors were cut to what may be read holds the
            # database's whole text.
            for run in runs:
                if run.error_message is not None:
                    run.error_message = MaintenanceJobCoreService.readable_error(
                        run.error_message
                    )
            return SchedulerJobResponse.model_validate(job), runs


# Global instance
scheduler_service = SchedulerCoreService()
