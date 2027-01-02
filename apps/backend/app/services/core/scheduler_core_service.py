"""
Custom async scheduler service - no external dependencies.

Single-tenant async scheduler for LuxSwirl. Uses the project's logger and
database session patterns.
"""

import asyncio
import json
import random
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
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
from app.core.storable_text import storable_text
from app.core.telemetry import create_service_span, record_exception_in_span, spanned
from app.crud.scheduler_crud import JobConfigurationCRUD, JobExecutionCRUD
from app.db import NO_CONDITIONS, Conditions, session_held_to, worker_session
from app.models.enum_model import SchedulerExecutionStatus
from app.models.scheduler_model import JobConfiguration

# Import job functions from cleanup + monitoring core services
from app.schemas.scheduler_schema import (
    SchedulerExecutionResponse,
    SchedulerJobResponse,
    SchedulerRunResult,
)
from app.services.core.check_run_core_service import cleanup_check_runs
from app.services.core.cleanup_core_service import (
    cleanup_check_artifacts,
    cleanup_notification_logs,
    cleanup_old_job_executions,
    cleanup_old_sessions,
    cleanup_stale_agents,
)
from app.services.core.database_maintenance_core_service import (
    run_database_maintenance,
    run_full_vacuum,
)
from app.services.core.heartbeat_core_service import check_heartbeats
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.monitoring_core_service import (
    collect_database_metrics,
    collect_operational_metrics,
)
from app.services.core.platform_watch_core_service import watch_platform
from app.services.core.silence_alert_core_service import evaluate_silence_alerts
from app.services.core.summary_report_send_core_service import send_summary_reports
from app.shared.logger import get_logger

logger = get_logger("luxswirl.scheduler")

# How long a stop waits for the jobs it cancelled to end, and then to give the
# leases back: Docker kills the server ten seconds after it asks it to stop.
STOP_JOBS_SECONDS = 2.0
_RELEASE_SECONDS = 1.5

# A lease this process took: the job's key and the token that holds it, which is
# the id of the run it is for too.
type _Lease = tuple[str, UUID]
# The task a run of a job, scheduled or by hand, runs in.
type _Run = asyncio.Task[None] | asyncio.Task[SchedulerRunResult]

# The longest a failed job waits for its next try.
MAX_BACKOFF_SECONDS = 3600
# How long to wait between the tries to record a run's outcome: the job is not run
# again for a database busy or away a moment.
RECORD_RETRY_DELAYS = (1.0, 3.0)
# Between two looks for jobs that are due, and after one that failed.
_PAUSE_SECONDS = 10.0
_PAUSE_ON_ERROR_SECONDS = 30.0
# A NUL as JSON writes it; a backslash of its own before it makes it plain text.
_JSON_NUL = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")
# What the record of a run says that a stop, or the end of its server, cut off.
CUT_OFF = "Cut off before its outcome was recorded"


@dataclass(frozen=True, slots=True)
class _Started:
    """A run whose row is committed, and what of its job it needs: no session is
    open while the job runs."""

    execution_id: UUID
    started_at: datetime
    function_name: str
    parameters: dict[str, Any]
    max_runtime_seconds: int


@dataclass(frozen=True, slots=True)
class _Outcome:
    """How a run ended."""

    status: SchedulerExecutionStatus
    completed_at: datetime
    output: dict[str, Any] | None = None
    error: str | None = None


def _finished_status(result: dict[str, Any] | None) -> SchedulerExecutionStatus:
    """A job that ended by itself succeeded, or answered `errors` of its own."""
    errors = result.get("errors") if result else None
    if errors is None:
        return SchedulerExecutionStatus.SUCCESS
    count = len(errors) if isinstance(errors, list) else errors
    return (
        SchedulerExecutionStatus.WARNING
        if count > 0
        else SchedulerExecutionStatus.SUCCESS
    )


def _require_storable(output: dict[str, Any] | None) -> None:
    """Refuse an output the history cannot hold.

    Raises:
        TypeError: It holds a value JSON has no form for.
        ValueError: It holds a NaN, a NUL or a lone surrogate.
    """
    written = json.dumps(output, ensure_ascii=False, allow_nan=False)
    if _JSON_NUL.search(written) or not storable_text(written):
        raise ValueError("The job's output holds a character no record can")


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
        # The leases on their way back, each in a task of its own, so a run
        # cancelled twice (its request cut off, then the server stopped) cuts none
        # off.
        self._returning: dict[_Lease, asyncio.Task[None]] = {}
        # Whether this process has closed the runs an earlier one left behind.
        self._swept = False
        # Strong references to the runs, scheduled and by hand. asyncio holds only a
        # WEAK reference to a running task, so a bare `create_task(...)` can be
        # garbage-collected mid-await: the lease stays held until it expires and
        # the job looks dispatched while nothing ran it.
        self._dispatched: set[_Run] = set()
        self.job_functions: dict[
            str, Callable[..., Coroutine[Any, Any, dict[str, Any]]]
        ] = {}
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
            "cleanup_check_runs": cleanup_check_runs,
            # Database maintenance
            "run_database_maintenance": run_database_maintenance,
            "run_full_vacuum": run_full_vacuum,
            # Monitoring jobs
            "collect_database_metrics": collect_database_metrics,
            "collect_operational_metrics": collect_operational_metrics,
            # Alerting jobs
            "check_heartbeats": check_heartbeats,
            "evaluate_silence_alerts": evaluate_silence_alerts,
            "watch_platform": watch_platform,
            "send_summary_reports": send_summary_reports,
        }

    @spanned()
    async def start(self) -> None:
        """Start the scheduler."""
        if self._running:
            return

        self._running = True
        self._task = asyncio.create_task(self._scheduler_loop())
        logger.info("Async scheduler started")

    @spanned()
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
        for lease in left:
            self._start_giving_back(lease)
        if self._returning:
            _, late = await asyncio.wait(
                set(self._returning.values()), timeout=_RELEASE_SECONDS
            )
            if late:
                for returning in late:
                    returning.cancel()
                logger.warning("Job leases not given back in time; they lapse")
        logger.info("Async scheduler stopped")

    def _start_giving_back(self, lease: _Lease) -> asyncio.Task[None]:
        """Give the lease back in a task of its own; the one under way, if any."""
        returning = self._returning.get(lease)
        if returning is None:
            returning = asyncio.create_task(self._give_back(lease))
            self._returning[lease] = returning
        return returning

    @spanned()
    async def _give_back(self, lease: _Lease) -> None:
        """Release the lease of a run that did not get to record its outcome, and
        say so on the run's row, in a transaction of its own."""
        try:
            async with worker_session() as db:
                await JobConfigurationCRUD.release_lease(db, *lease)
                await JobExecutionCRUD.cut_off(db, lease[1], CUT_OFF, datetime.now(UTC))
        except Exception as exc:
            record_exception_in_span(exc)
            # The database gone, say: whoever stops the run goes on.
            logger.exception(
                "Job lease not given back; it lapses", extra={"job_key": lease[0]}
            )
        finally:
            self._returning.pop(lease, None)
        self._leases.pop(lease, None)

    @staticmethod
    @spanned()
    async def _close_lapsed(db: AsyncSession, now: datetime) -> None:
        """Clear the leases that lapsed, and say on the run each was for that it was
        cut off: its server ended without giving the lease back."""
        job_keys = await JobConfigurationCRUD.clear_lapsed_leases(db, now)
        if job_keys:
            await JobExecutionCRUD.cut_off_running(db, job_keys, CUT_OFF)
            logger.warning(
                "Job leases lapsed; their runs were cut off",
                extra={"job_keys": job_keys},
            )

    def _keep(self, run: _Run) -> None:
        """Hold a run's task until it ends."""
        self._dispatched.add(run)
        run.add_done_callback(self._dispatched.discard)

    async def _scheduler_loop(self) -> None:
        """Main scheduler loop: one pass after another until the stop."""
        while self._running:
            pause = await self._poll()
            await asyncio.sleep(pause)

    @spanned()
    async def _poll(self) -> float:
        """One pass, which no error ends the loop by; how long to wait for the next."""
        try:
            await self._process_due_jobs()
        # swallowed-exceptions: the next pass looks again, later.
        except Exception as e:
            record_exception_in_span(e)
            logger.exception(
                "Scheduler loop error", extra={"error_type": type(e).__name__}
            )
            return _PAUSE_ON_ERROR_SECONDS
        return _PAUSE_SECONDS

    @spanned()
    async def _process_due_jobs(self) -> None:
        """
        Process all jobs that are due to run.

        Uses SELECT FOR UPDATE SKIP LOCKED for distributed locking.
        """
        dispatch: list[_Lease] = []
        async with worker_session() as db:
            now = datetime.now(UTC)
            await self._close_lapsed(db, now)
            if not self._swept:
                # Once a process, even if it fails: it reads the whole history. What
                # it finds an older release left, which cleared the lease alone.
                self._swept = True
                await JobExecutionCRUD.cut_off_unleased(db, CUT_OFF, now)

            # Select due jobs no lease holds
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
        # only after that: _execute_job opens sessions of its own and re-verifies
        # each lease.
        for lease in dispatch:
            run = asyncio.create_task(self._execute_job(*lease))
            self._leases[lease] = run
            self._keep(run)

    @spanned()
    async def _execute_job(self, job_key: str, lease_token: UUID) -> None:
        """Run a due job this call holds the lease of."""
        await self._run_leased((job_key, lease_token), by_hand=False)

    @spanned()
    async def _run_leased(
        self, lease: _Lease, *, by_hand: bool
    ) -> SchedulerRunResult | None:
        """Run a job this call holds the lease of, and record the run. The answer to
        a run by hand; None for a scheduled one, and when the job or its lease is gone.

        The run's row is committed first, the job runs with no session open (the
        database ends a transaction left idle for 30 s, and a job may take minutes),
        and the outcome is recorded with the count and the lease given back, in one
        transaction. A run cut off before that gives its lease back all the same.
        """
        try:
            result = await self._run_and_record(lease, by_hand)
        except asyncio.CancelledError as exc:
            record_exception_in_span(exc)
            await asyncio.shield(self._start_giving_back(lease))
            raise
        except Exception as exc:
            record_exception_in_span(exc)
            await asyncio.shield(self._start_giving_back(lease))
            if by_hand:
                raise
            logger.exception("Job run not recorded", extra={"job_key": lease[0]})
            return None
        self._leases.pop(lease, None)
        return result

    @spanned()
    async def _run_and_record(
        self, lease: _Lease, by_hand: bool
    ) -> SchedulerRunResult | None:
        """`_run_leased`, but for what a run that breaks off leaves to do."""
        started = await self._start_run(lease, by_hand)
        if started is None:
            return None
        outcome = await self._call(lease[0], started, by_hand)
        for delay in RECORD_RETRY_DELAYS:
            try:
                return await self._record(lease, started, outcome, by_hand)
            except Exception as exc:
                record_exception_in_span(exc)
                logger.warning(
                    "Job outcome not recorded yet",
                    exc_info=True,
                    extra={"job_key": lease[0], "retry_in_seconds": delay},
                )
            await asyncio.sleep(delay)
        try:
            return await self._record(lease, started, outcome, by_hand)
        except Exception as e:
            record_exception_in_span(e)
            if outcome.status == SchedulerExecutionStatus.FAILED:
                raise
            # A success the database keeps refusing: say that, rather than nothing.
            logger.exception(
                "Job outcome refused; recorded as failed", extra={"job_key": lease[0]}
            )
            outcome = replace(
                outcome,
                status=SchedulerExecutionStatus.FAILED,
                output=None,
                error=_readable(e),
            )
            return await self._record(lease, started, outcome, by_hand)

    @spanned()
    async def _start_run(self, lease: _Lease, by_hand: bool) -> _Started | None:
        """Commit the run's row, if the lease is still this run's."""
        job_key, lease_token = lease
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key_with_lease(
                db, job_key, lease_token
            )
            if job is None:
                logger.warning("Lost lease for job", extra={"job_key": job_key})
                return None
            if by_hand:
                logger.info(
                    "Synchronously executing job",
                    extra={"job_key": job_key, "display_name": job.display_name},
                )
            execution = await JobExecutionCRUD.create_execution(
                db,
                execution_id=lease_token,
                job_key=job_key,
                job_name=job.display_name,
                category=job.category,
                started_at=datetime.now(UTC),
                status=SchedulerExecutionStatus.RUNNING,
            )
            return _Started(
                execution_id=lease_token,
                started_at=execution.started_at,
                function_name=job.function_name,
                parameters=dict(job.parameters or {}),
                max_runtime_seconds=job.max_runtime_seconds,
            )

    async def _call(self, job_key: str, started: _Started, by_hand: bool) -> _Outcome:
        """Run the job's function within its limit; a failure is an outcome too."""
        # The run's own limit: a TimeoutError the job raises itself (a connect or
        # query timeout) is a failure with a cause, not this.
        deadline = asyncio.timeout(started.max_runtime_seconds)
        try:
            func = self.job_functions.get(started.function_name)
            if func is None:
                raise LookupError(f"Function '{started.function_name}' not found")
            async with deadline:
                with create_service_span(
                    "SchedulerCoreService", "run_job", root=True
                ) as span:
                    span.set_attribute("job.key", job_key)
                    result = await func(**started.parameters)
            _require_storable(result)
            return _Outcome(_finished_status(result), datetime.now(UTC), result)
        except Exception as e:
            record_exception_in_span(e)
            # The limit cancelled the job: whatever its cancellation raised
            # (TimeoutError, or an error from its own cleanup) is not the cause.
            if deadline.expired():
                error = f"Job timed out after {started.max_runtime_seconds} seconds"
                logger.warning(
                    "Manual job run failed" if by_hand else "Job timed out",
                    extra={"job_key": job_key, "error": error},
                )
            else:
                error = _readable(e)
                if by_hand:
                    logger.warning(
                        "Manual job run failed",
                        exc_info=True,
                        extra={"job_key": job_key, "error_type": type(e).__name__},
                    )
                else:
                    logger.exception(
                        "Job failed",
                        extra={"job_key": job_key, "error_type": type(e).__name__},
                    )
            return _Outcome(
                SchedulerExecutionStatus.FAILED, datetime.now(UTC), error=error
            )

    @spanned()
    async def _record(
        self, lease: _Lease, started: _Started, outcome: _Outcome, by_hand: bool
    ) -> SchedulerRunResult | None:
        """Record how a run ended: its row, the job's counts and next run, and the
        lease given back. The answer to a run by hand; None for a scheduled one, and
        when the job was deleted meanwhile."""
        job_key, lease_token = lease
        duration = (outcome.completed_at - started.started_at).total_seconds()
        failed = outcome.status == SchedulerExecutionStatus.FAILED
        async with worker_session() as db:
            # The job's row first, as every write of both takes them.
            job = await JobConfigurationCRUD.lock(db, job_key)
            recorded = await JobExecutionCRUD.finish(
                db,
                started.execution_id,
                status=outcome.status,
                completed_at=outcome.completed_at,
                duration_seconds=duration,
                output=outcome.output,
                error_message=outcome.error,
            )
            if job is None:
                logger.warning("Job deleted during its run", extra={"job_key": job_key})
                return None
            if recorded:
                await self._settle(db, job, lease_token, outcome, by_hand)
            else:
                # An earlier try landed though its answer was lost: all is counted.
                logger.info("Job outcome already recorded", extra={"job_key": job_key})
            # Nobody waits for the answer of a scheduled run.
            answer = (
                SchedulerRunResult(
                    status=outcome.status,
                    execution_id=started.execution_id,
                    duration_seconds=duration,
                    error=outcome.error,
                    output=outcome.output,
                    job=await self._described(db, job),
                )
                if by_hand
                else None
            )
        if not failed:
            logger.info(
                "Job completed with errors"
                if outcome.status == SchedulerExecutionStatus.WARNING
                else "Job completed successfully",
                extra={"job_key": job_key, "duration": duration},
            )
        return answer

    @spanned()
    async def _settle(
        self,
        db: AsyncSession,
        job: JobConfiguration,
        lease_token: UUID,
        outcome: _Outcome,
        by_hand: bool,
    ) -> None:
        """Give the run's lease back, count the run and set the job's next."""
        # Only while this run still holds it.
        if not await JobConfigurationCRUD.release_lease(db, job.job_key, lease_token):
            logger.warning(
                "Lease lapsed during the run", extra={"job_key": job.job_key}
            )
        if outcome.status != SchedulerExecutionStatus.FAILED:
            await JobConfigurationCRUD.count_success(
                db,
                job,
                outcome.status,
                datetime.now(UTC),
                self._calculate_next_run(job),
            )
        elif by_hand:
            await JobConfigurationCRUD.count_failure(
                db, job, datetime.now(UTC), counts_as_retry=False
            )
        else:
            await self._handle_job_failure(db, job, outcome.error or "")

    @spanned()
    async def _handle_job_failure(
        self, db: AsyncSession, job: JobConfiguration, error: str
    ) -> None:
        """
        Handle job failure with retries.

        Retry behavior:
        - retry_limit = 0: Never auto-disable (infinite retries, critical jobs)
        - retry_limit > 0: Disable after retry_limit consecutive failures
        """
        await JobConfigurationCRUD.count_failure(
            db, job, datetime.now(UTC), counts_as_retry=True
        )

        # retry_limit = 0 means "never auto-disable" (infinite retries)
        if job.retry_limit == 0 or job.retry_count <= job.retry_limit:
            # Exponential backoff, its exponent held to where the cap is long past.
            doublings = min(job.retry_count - 1, 12)
            backoff = min(job.backoff_seconds * 2**doublings, MAX_BACKOFF_SECONDS)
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
            # Fixed-rate scheduling: the first slot from now, counted in whole
            # intervals from when the job was SUPPOSED to run, before or after now
            # (a run by hand, a backoff or a switch off and on comes before it).
            interval = timedelta(seconds=job.interval_seconds or 60)
            base_time = job.next_run_at or now_utc
            next_run = base_time + interval * ((now_utc - base_time) // interval + 1)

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

        # A manual job has no next run.
        return None

    # =========================================================================
    # Admin API methods
    # =========================================================================

    @staticmethod
    @spanned()
    async def _described(
        db: AsyncSession, job: JobConfiguration
    ) -> SchedulerJobResponse:
        """The job as every answer gives it, with the mean of its runs."""
        means = await JobExecutionCRUD.mean_durations(db, job.job_key)
        return SchedulerJobResponse.of(job, means.get(job.job_key))

    @spanned()
    async def get_all_jobs(self) -> list[SchedulerJobResponse]:
        """Get all job configurations."""
        async with worker_session() as db:
            jobs = await JobConfigurationCRUD.get_all_ordered(db)
            means = await JobExecutionCRUD.mean_durations(db)
            return [
                SchedulerJobResponse.of(job, means.get(job.job_key)) for job in jobs
            ]

    @spanned()
    async def get_job(self, job_key: str) -> SchedulerJobResponse:
        """One job configuration.

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        async with worker_session() as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)
            if not job:
                raise SchedulerJobNotFoundException(job_key)
            return await self._described(db, job)

    @spanned()
    async def set_job_enabled(
        self, db: AsyncSession, job_key: str, enabled: bool
    ) -> SchedulerJobResponse:
        """Turn a job on or off; asking twice changes nothing more. A job turned
        back on is scheduled from now, not from a run time that has passed.

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        job = await JobConfigurationCRUD.lock(db, job_key)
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
        return await self._described(db, job)

    @spanned()
    async def toggle_job(self, db: AsyncSession, job_key: str) -> SchedulerJobResponse:
        """
        Toggle a job's enabled status, as `set_job_enabled` sets it.

        Args:
            db: Database session
            job_key: Job ID to toggle

        Returns:
            The updated job

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        job = await JobConfigurationCRUD.lock(db, job_key)

        if not job:
            raise SchedulerJobNotFoundException(job_key)

        job.enabled = not job.enabled
        if job.enabled:
            job.next_run_at = self._calculate_next_run(job)
        job = await JobConfigurationCRUD.save_job(db, job)

        logger.info("Toggled job", extra={"job_key": job_key, "enabled": job.enabled})
        return await self._described(db, job)

    @spanned()
    async def execute_job_synchronously(
        self, job_key: str, *, let_in_by: Conditions = NO_CONDITIONS
    ) -> SchedulerRunResult:
        """
        Execute a job synchronously (wait for completion).

        Used for manual triggering from admin panel.

        Args:
            job_key: Job ID to run
            let_in_by: What let the request that asks in (`conditions_of`): the job
                starts only while it holds.

        Returns:
            The run's outcome; a failed run carries its error. The run is
            recorded either way.

        Raises:
            SchedulerJobNotFoundException: If job not found
            SchedulerJobBusyException: A run of the job (scheduled or by hand)
                holds its lease.
        """
        # A task of its own: a request cut off cancels every await of its own
        # cleanup too, and the run's must finish (its record, its lease).
        run = asyncio.create_task(self._run_by_hand(job_key, let_in_by))
        self._keep(run)
        try:
            return await asyncio.shield(run)
        except asyncio.CancelledError as exc:
            record_exception_in_span(exc)
            run.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({run})
            raise

    @spanned()
    async def _run_by_hand(
        self, job_key: str, let_in_by: Conditions
    ) -> SchedulerRunResult:
        """Lease the job and run it."""
        lease_token = await self._lease_for_manual_run(job_key, let_in_by)
        result = await self._run_leased((job_key, lease_token), by_hand=True)
        if result is None:
            raise SchedulerJobNotFoundException(job_key)
        return result

    @spanned()
    async def _lease_for_manual_run(self, job_key: str, let_in_by: Conditions) -> UUID:
        """Take the job's lease, as the scheduler does for a due job, so no other
        run starts while this one runs; committed before the run begins."""
        async with session_held_to(let_in_by) as db:
            job = await JobConfigurationCRUD.get_by_job_key(db, job_key)
            if not job:
                raise SchedulerJobNotFoundException(job_key)
            lease_token = uuid4()
            now = datetime.now(UTC)
            await self._close_lapsed(db, now)
            expires_at = now + timedelta(seconds=job.max_runtime_seconds * 2)
            if not await JobConfigurationCRUD.take_lease(
                db, job_key, lease_token, now, expires_at
            ):
                raise SchedulerJobBusyException(job_key)
            self._leases[job_key, lease_token] = asyncio.current_task()
            return lease_token

    @spanned()
    async def reset_job(self, db: AsyncSession, job_key: str) -> SchedulerJobResponse:
        """
        Reset a job's retry state and re-enable it.

        The row is held from the read: a failing run may be turning the job off.

        Args:
            db: Database session
            job_key: Job ID to reset

        Returns:
            The updated job

        Raises:
            SchedulerJobNotFoundException: If job not found
        """
        job = await JobConfigurationCRUD.lock(db, job_key)

        if not job:
            raise SchedulerJobNotFoundException(job_key)

        job.retry_count = 0
        job.failed_runs = 0
        # Schedule next run if it was disabled
        if not job.enabled:
            job.enabled = True
            job.next_run_at = self._calculate_next_run(job)
        job = await JobConfigurationCRUD.save_job(db, job)

        logger.info("Job reset", extra={"job_key": job_key})
        return await self._described(db, job)

    @spanned()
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
            return await self._described(db, job), runs


# Global instance
scheduler_service = SchedulerCoreService()
