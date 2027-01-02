"""
Job processor for agent-side job execution.

Manages a priority queue of jobs, enforces concurrency limits,
and handles job execution with proper error handling.
"""

import asyncio
import contextlib
import itertools
from collections.abc import Callable
from typing import Any

import httpx

from app.agent import server_api
from app.agent.admission import Admission
from app.agent.http_client import is_servers_error, server_refused
from app.agent.result_limits import json_body, sendable
from app.core.telemetry import create_client_span
from app.core.tracing import traced
from app.shared.agent_protocol import REFUSAL_STATUSES, response_data
from app.shared.jobs.base import BaseJob
from app.shared.logger import get_logger

# The server's limit on a job's error (`JobResultSubmit.error`).
MAX_JOB_ERROR_CHARS = 5000


def _answered(response: httpx.Response) -> bool:
    """Whether this is the server's own answer, which asking again will not change:
    a success, a refusal it marked, or its JSON error (a job it does not have, a
    result it cannot store). Else the server is down or busy, or a proxy spoke for
    it (its error page, its 401), and the request is worth sending again."""
    status = response.status_code
    if status < 300 or status == 413 or server_refused(response):
        return True
    if status >= 500 or status in REFUSAL_STATUSES or status in (408, 429):
        return False
    return is_servers_error(response)


def _job_status(response: httpx.Response) -> str | None:
    """The job's status in the server's answer to its start; None when the answer
    names none, and so is not the server's."""
    try:
        status = response_data(response.json()).get("status")
    except ValueError:
        return None
    return status if isinstance(status, str) else None


class JobProcessor:
    """
    Processes jobs received from the server via heartbeat.

    Features:
    - Priority queue (higher priority runs first)
    - Concurrency control (configurable max concurrent jobs)
    - Job type registry (pluggable job handlers)
    - Result submission to server
    - Queue statistics for heartbeat reporting
    """

    # The longest one start notice waits for its answer.
    START_NOTICE_TIMEOUT = 5.0
    # The waits, in seconds, between the attempts at a job's start notice and at its
    # result while the server does not answer: about four minutes, past a restart or
    # an upgrade of the server.
    RETRY_DELAYS: tuple[float, ...] = (1, 2, 5, 10, 20, 30, 60, 60, 60)

    def __init__(self, config: dict[str, Any]):
        """
        Initialize job processor.

        Args:
            config: Agent configuration dictionary
        """
        self.config = config
        self.logger = get_logger("luxswirl.agent.job_processor")

        # Concurrency control
        self.max_concurrent = config.get("job_queue_size", 5)
        self.semaphore = asyncio.Semaphore(self.max_concurrent)

        # Job queue: (priority, sequence, job_data). The sequence breaks ties in
        # arrival order, so the heap never compares two job dicts (TypeError).
        self.job_queue: asyncio.PriorityQueue[tuple[int, int, dict[str, Any]]] = (
            asyncio.PriorityQueue()
        )
        self._sequence = itertools.count()

        # The task running each job, by job id, while it runs (heartbeat jobs_running).
        self.active_jobs: dict[str, asyncio.Task[Any]] = {}

        # Job type registry
        self.job_registry: dict[str, type[BaseJob]] = {}

        # Statistics (reset on each heartbeat)
        self.stats = {
            "jobs_completed_since_last": 0,
            "jobs_failed_since_last": 0,
            "total_completed": 0,
            "total_failed": 0,
        }

        # HTTP client for result submission
        self.client: httpx.AsyncClient | None = None

        # Running flag
        self.running = False

        # Background worker task
        self.worker_task: asyncio.Task[None] | None = None

        # The server's word on whether the agent may run jobs (set by the
        # agent, shared with the heartbeat and the checks fetch).
        self.admission = Admission()

    def register_job_type(self, job_class: type[BaseJob]) -> None:
        """
        Register a job handler class.

        Args:
            job_class: Job handler class (must inherit from BaseJob)
        """
        job_type = job_class.job_type
        self.job_registry[job_type] = job_class
        self.logger.info(
            "Registered job type",
            extra={"job_type": job_type},
        )

    async def start(self) -> None:
        """Start the job processor."""
        if self.running:
            return

        self.running = True

        # Create HTTP client
        auth_key = self.config.get("auth_key")
        job_timeout = self.config.get("job_timeout", 30.0)
        self.client = traced(
            httpx.AsyncClient(
                timeout=job_timeout,
                headers={
                    "User-Agent": "LuxSwirl-Agent/1.0",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {auth_key}" if auth_key else "",
                },
            )
        )

        # Start background worker
        self.worker_task = asyncio.create_task(self._job_worker())

        self.logger.info(
            "Job processor started",
            extra={"max_concurrent": self.max_concurrent},
        )

    async def stop(self) -> None:
        """Stop the job processor and clean up."""
        if not self.running:
            return

        self.logger.info("Stopping job processor")
        self.running = False

        # Cancel worker task
        if self.worker_task and not self.worker_task.done():
            self.worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.worker_task

        # Cancel active jobs
        for _job_id, task in list(self.active_jobs.items()):
            if not task.done():
                task.cancel()
                # swallowed-exceptions: the job was cancelled here, at shutdown, on
                # purpose; its CancelledError is that cancel arriving, not a failure.
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        # Close HTTP client
        if self.client:
            await self.client.aclose()
            self.client = None

        self.logger.info("Job processor stopped")

    def _stopped(self) -> bool:
        """True once stop() has run.

        Re-read after every await: stop() runs on another task, so the flag can
        change while this one is suspended. A method call, not the bare attribute,
        so a type checker does not carry a `while self.running` narrowing across
        the await and call the exit branch unreachable.
        """
        return not self.running

    def halt(self) -> None:
        """The server holds the agent out: discard every queued job and
        cancel the running ones. The server fails them itself, in the
        transaction that holds the agent out."""
        while True:
            try:
                self.job_queue.get_nowait()
            # swallowed-exceptions: an empty queue is the end of the drain.
            except asyncio.QueueEmpty:
                break
            self.job_queue.task_done()
        for job_id, task in list(self.active_jobs.items()):
            if not task.done():
                self.logger.warning(
                    "Cancelling a running job: the server holds this agent out",
                    extra={"job_id": job_id},
                )
                task.cancel()

    def cancel_jobs(self, job_ids: object) -> None:
        """Cancel the running jobs a heartbeat's answer names, cancelled or
        deleted on the server: each ends with its subprocesses and sends no
        result. An id of no job running here, or an answer that is no list of
        ids, changes nothing."""
        for job_id in job_ids if isinstance(job_ids, list) else ():
            task = self.active_jobs.get(job_id) if isinstance(job_id, str) else None
            if task is not None and not task.done():
                self.logger.info(
                    "Cancelling a running job: it was cancelled on the server",
                    extra={"job_id": job_id},
                )
                task.cancel()

    async def enqueue_jobs(self, jobs: list[dict[str, Any]]) -> None:
        """
        Enqueue jobs from heartbeat response.

        Args:
            jobs: List of job dispatch dictionaries from heartbeat
        """
        if not jobs:
            return

        for job_data in jobs:
            # Negative priority: the heap pops the smallest, and higher runs first.
            priority = -int(job_data.get("priority", 0))
            await self.job_queue.put((priority, next(self._sequence), job_data))

        self.logger.info(
            "Enqueued jobs",
            extra={"job_count": len(jobs), "queue_size": self.job_queue.qsize()},
        )

    async def _job_worker(self) -> None:
        """Background worker that processes jobs from the queue."""
        self.logger.info("Job worker started")

        while self.running:
            try:
                # Get job from queue (with timeout to allow clean shutdown)
                try:
                    _priority, _sequence, job_data = await asyncio.wait_for(
                        self.job_queue.get(),
                        timeout=1.0,
                    )
                # swallowed-exceptions: an empty queue for one second is the
                # normal idle poll (so stop() is seen); no job was taken.
                except TimeoutError:
                    continue

                # Execute job with concurrency control
                async with self.semaphore:
                    if self._stopped():
                        break

                    job_id = str(job_data.get("job_id"))
                    # Its own task, so a hold cancels the job and not the
                    # worker.
                    job_task = asyncio.create_task(self._execute_job(job_data))
                    self.active_jobs[job_id] = job_task
                    try:
                        await asyncio.wait({job_task})
                    except asyncio.CancelledError:
                        # The worker is stopped: its job goes with it.
                        job_task.cancel()
                        # swallowed-exceptions: the job was cancelled here, with
                        # its stopped worker, on purpose; that cancel is no failure.
                        with contextlib.suppress(asyncio.CancelledError):
                            await job_task
                        raise
                    finally:
                        self.active_jobs.pop(job_id, None)
                    if not job_task.cancelled() and job_task.exception():
                        self.logger.error(
                            "Job failed outside its handler",
                            extra={"job_id": job_id},
                            exc_info=job_task.exception(),
                        )

                # Mark task as done
                self.job_queue.task_done()

            except asyncio.CancelledError:
                break
            # swallowed-exceptions: one failed job must not end the processor — the failure is reported back with the job
            except Exception:
                self.logger.exception("Error in job worker")

        self.logger.info("Job worker stopped")

    async def _execute_job(self, job_data: dict[str, Any]) -> None:
        """Run one job, registered as running (`active_jobs`) so that a hold
        (`halt`) or a stop cancels it."""
        job_id = str(job_data.get("job_id"))
        current = asyncio.current_task()
        registered = current is not None and job_id not in self.active_jobs
        if registered and current is not None:
            self.active_jobs[job_id] = current
        try:
            await self._run_job(job_data)
        finally:
            if registered:
                self.active_jobs.pop(job_id, None)

    async def _run_job(self, job_data: dict[str, Any]) -> None:
        """
        Execute a single job.

        Args:
            job_data: Job dispatch data from heartbeat
        """
        job_id = str(job_data.get("job_id"))
        if self.admission.held:
            self.logger.warning(
                "Not running a job: the server holds this agent out",
                extra={"job_id": job_id},
            )
            return
        job_type: str | None = job_data.get("job_type")
        params = job_data.get("params", {})
        timeout = job_data.get("timeout_seconds", 300)

        self.logger.info(
            "Executing job",
            extra={"job_id": str(job_id), "job_type": job_type},
        )

        # Check if job type is registered
        job_class = self.job_registry.get(job_type) if job_type else None
        if not job_class:
            self.logger.error(
                "Unknown job type",
                extra={"job_type": job_type},
            )
            await self._submit_result(
                job_id,
                {
                    "status": "failed",
                    "result": None,
                    "error": f"Unknown job type: {job_type}",
                },
            )
            self.stats["jobs_failed_since_last"] += 1
            self.stats["total_failed"] += 1
            return

        # Create job handler
        try:
            job = job_class(job_id=job_id, params=params)
        except Exception as e:
            self.logger.exception("Failed to create job handler")
            await self._submit_result(
                job_id,
                {
                    "status": "failed",
                    "result": None,
                    "error": f"Failed to create job handler: {str(e)}",
                },
            )
            self.stats["jobs_failed_since_last"] += 1
            self.stats["total_failed"] += 1
            return

        if not await self._notify_started(job_id):
            return

        # Execute job with timeout
        try:
            result_data = await asyncio.wait_for(job.run(), timeout=timeout)

            # Update stats
            if result_data["status"] == "completed":
                self.stats["jobs_completed_since_last"] += 1
                self.stats["total_completed"] += 1
            else:
                self.stats["jobs_failed_since_last"] += 1
                self.stats["total_failed"] += 1

            # Submit results to server
            await self._submit_result(job_id, result_data)

        except TimeoutError:
            self.logger.exception(
                "Job timed out",
                extra={"job_id": str(job_id), "timeout_seconds": timeout},
            )
            await self._submit_result(
                job_id,
                {
                    "status": "failed",
                    "result": None,
                    "error": f"Job timed out after {timeout} seconds",
                },
            )
            self.stats["jobs_failed_since_last"] += 1
            self.stats["total_failed"] += 1

        except Exception as e:
            self.logger.exception(
                "Job execution error",
                extra={"job_id": str(job_id)},
            )
            await self._submit_result(
                job_id,
                {
                    "status": "failed",
                    "result": None,
                    "error": str(e),
                },
            )
            self.stats["jobs_failed_since_last"] += 1
            self.stats["total_failed"] += 1

    def _job_url(self, job_id: str, action: str) -> str:
        """The server's URL for `action` (start, results) on one of this agent's jobs."""
        return server_api.job_url(self.config, job_id, action)

    async def _send(
        self,
        job_id: str,
        action: str,
        answered: Callable[[httpx.Response], bool],
        **request: Any,
    ) -> httpx.Response | None:
        """POST `action` on the job until the server has `answered` it, waiting
        `RETRY_DELAYS` between attempts; None when it never did. A stop or a hold
        cancels the job's task, and the waiting with it, so neither waits on this.
        """
        for delay in (*self.RETRY_DELAYS, None):
            if self.client is None:
                self.logger.warning(
                    "No server client: nothing sent for the job",
                    extra={"job_id": job_id, "action": action},
                )
                return None
            try:
                with create_client_span("JobProcessor", "post_job"):
                    response = await self.client.post(
                        self._job_url(job_id, action), **request
                    )
            # swallowed-exceptions: the server is unreachable, or a new agent key
            # just replaced the client: the next attempt reads both afresh.
            except (httpx.HTTPError, RuntimeError) as e:
                self.logger.warning(
                    "Could not reach the server about a job",
                    extra={
                        "job_id": job_id,
                        "action": action,
                        "error_type": type(e).__name__,
                    },
                )
            else:
                if answered(response):
                    return response
                self.logger.warning(
                    "The server did not take a request about a job",
                    extra={
                        "job_id": job_id,
                        "action": action,
                        "status_code": response.status_code,
                    },
                )
            if delay is not None:
                await asyncio.sleep(delay)
        return None

    async def _notify_started(self, job_id: str) -> bool:
        """Tell the server the job begins; whether the job may run: only when the
        server answers that it is running.

        A job cancelled or deleted since it was handed over does not run: the
        server answers with its status, or with its own 404. The server's refusal of
        the agent (a 401 or 403 it marked, its 404 marked `agent-unknown`) holds the
        agent out too (`Admission`). An answer that is not the server's (it is down
        or restarting, a proxy's page or unmarked 404) changes nothing: the notice is
        sent again, and a job whose start the server never confirms does not run.
        """
        response = await self._send(
            job_id,
            "start",
            lambda answer: (
                _answered(answer)
                and (answer.status_code >= 300 or _job_status(answer) is not None)
            ),
            timeout=self.START_NOTICE_TIMEOUT,
        )
        if response is None:
            self.logger.error(
                "The server never confirmed the job's start: not running it",
                extra={"job_id": job_id},
            )
            return False
        if server_refused(response):
            self.logger.warning(
                "The server refused the job's start: not running it",
                extra={"job_id": job_id, "status_code": response.status_code},
            )
            self.admission.hold(f"a job's start is refused {response.status_code}")
            return False
        status = _job_status(response) if response.status_code < 300 else None
        if status != "running":
            self.logger.warning(
                "The job is not to run: not running it",
                extra={
                    "job_id": job_id,
                    "status_code": response.status_code,
                    "job_status": status,
                },
            )
            return False
        return True

    async def _submit_result(self, job_id: str, result_data: dict[str, Any]) -> None:
        """
        Submit job results to server, again while it does not answer (`_send`). The
        server keeps the first result it stores, so one sent twice is one result.

        Args:
            job_id: Job UUID
            result_data: Result data (status, result, error)
        """
        # What a scan read off the network can hold text no request can carry.
        fitted = sendable(result_data)
        if isinstance(fitted.get("error"), str):
            fitted["error"] = fitted["error"][:MAX_JOB_ERROR_CHARS]
        response = await self._send(
            job_id,
            "results",
            _answered,
            content=json_body(fitted),
            headers={"Content-Type": "application/json"},
        )
        if response is not None and response.status_code < 300:
            self.logger.info(
                "Successfully submitted results for job",
                extra={"job_id": job_id},
            )
        else:
            self.logger.error(
                "The job's result is lost: the server did not take it",
                extra={
                    "job_id": job_id,
                    "status_code": response.status_code
                    if response is not None
                    else None,
                },
            )

    def get_stats(self) -> dict[str, Any]:
        """
        Get job processor statistics.

        Returns:
            Dictionary with queue stats for heartbeat
        """
        stats = {
            "jobs_pending": self.job_queue.qsize(),
            "jobs_running": len(self.active_jobs),
            "running_job_ids": list(self.active_jobs),
            "jobs_completed_since_last": self.stats["jobs_completed_since_last"],
            "jobs_failed_since_last": self.stats["jobs_failed_since_last"],
        }

        # Reset per-heartbeat counters
        self.stats["jobs_completed_since_last"] = 0
        self.stats["jobs_failed_since_last"] = 0

        return stats
