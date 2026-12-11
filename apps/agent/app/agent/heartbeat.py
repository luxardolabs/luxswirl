"""
Agent heartbeat management.

Handles periodic heartbeat communication with the server, including:
- System metrics collection (CPU, memory, queue stats)
- Dynamic configuration updates from server
- Agent approval status monitoring
- Job assignment reception
"""

import asyncio
import contextlib
import logging
import os
import resource as sys_resource
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import psutil

from app.agent import server_api
from app.agent.admission import Admission
from app.agent.http_client import (
    is_marked_refusal,
    names_agent_unknown,
    refuses_agent_key,
    refuses_recovery_secret,
    refuses_registration_key,
    server_client,
    server_refused,
)
from app.checks._ssrf_policy import apply_server_policy
from app.shared.agent_protocol import response_data as protocol_response_data
from app.shared.logger import get_logger

if TYPE_CHECKING:
    from app.agent.credentials import AgentCredentials
    from app.agent.job_processor import JobProcessor
    from app.agent.reporter import Reporter
    from app.checks.base import BaseCheck

logger = get_logger("luxswirl.agent.heartbeat")


# Liveness stamp read by the Docker HEALTHCHECK (scripts/healthcheck.py alive). Written only on a
# heartbeat the server ACCEPTED, so a wedged agent stops stamping and reads unhealthy even
# though its process is still alive.
# A fixed path: the image's HEALTHCHECK names it (apps/agent/Dockerfile).
HEALTH_FILE = Path("/app/data/agent_health")


def _stamp_liveness() -> None:
    """Record a successful heartbeat for the container health check (best-effort)."""
    try:
        HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        HEALTH_FILE.write_text(str(time.time()))
    except (
        OSError
    ) as exc:  # a read-only/missing volume must never kill the heartbeat loop
        logger.debug("Could not write liveness stamp", extra={"error": str(exc)})


class HeartbeatSender:
    """Manages periodic heartbeat communication with the server."""

    def __init__(
        self,
        config: dict[str, Any],
        metrics: dict[str, Any],
        reporter: Reporter,
        job_processor: JobProcessor,
        credentials: AgentCredentials,
        process: psutil.Process,
        # Callbacks to agent methods
        on_config_reload: Callable[[], Awaitable[bool]] | None,
        on_agent_approved: Callable[[], Awaitable[bool]] | None,
    ) -> None:
        """
        Initialize heartbeat sender.

        Args:
            config: Agent configuration
            metrics: Agent metrics dict
            reporter: Reporter instance for batch metrics
            job_processor: JobProcessor instance for job stats
            credentials: AgentCredentials instance
            process: psutil.Process for system metrics
            on_config_reload: Callback to reload checks when config changes;
                True when the server served them
            on_agent_approved: Callback when agent gets approved (to update HTTP clients)
        """
        self.config = config
        self.metrics = metrics
        self.reporter = reporter
        self.job_processor = job_processor
        self.credentials = credentials
        self.process = process
        self.on_config_reload = on_config_reload
        self.on_agent_approved = on_agent_approved
        self.logger = logger

        # State. `_stop` is the stop signal the loop waits on, so stop() wakes
        # it at once instead of at the next poll.
        self.running = False
        self._stop = asyncio.Event()
        self.last_heartbeat_time = time.time()

        # Dynamic configuration (can be updated via heartbeat response)
        self.heartbeat_interval = config.get("heartbeat_interval", 60)
        self.max_concurrent_checks = config.get("max_concurrent_checks", 200)
        self.watchdog_interval = config.get("watchdog_interval", 30)
        self.watchdog_stall_threshold = config.get("watchdog_stall_threshold", 3)

        # Config version tracking: the first heartbeat response sets the
        # baseline, and every change after it (to or from None too) reloads.
        self.config_version: str | None = None
        self.config_version_known = False

        # The checks are also re-fetched once check_sync_interval has passed
        # since they were last loaded (at startup, then at each reload), in
        # case a change reached the server without changing the version.
        self.check_sync_interval = config.get("check_sync_interval", 60)
        self.last_check_sync = time.monotonic()

        # Set once the server refuses the agent's own key (regenerated or
        # revoked), by its marked refusal: only then do heartbeats carry the
        # recovery secret, the agent recovers a new key, and it does not stamp
        # its liveness file until it has one. A 401 or 403 the server did not
        # mark (a proxy's, a gateway's) changes nothing: the heartbeat is
        # tried again at the next interval, like any failed one.
        self.key_refused = False
        # The no-recovery-secret refusal is logged once, not every heartbeat.
        self._unrecoverable_logged = False
        # Called when the server refuses the recovery secret too (the key was
        # revoked, which voids the secret): set by the agent, which then asks
        # recover-key once and, refused there as well, registers again.
        self.on_recovery_secret_refused: Callable[[], Awaitable[bool]] | None = None
        # Set by the server's marked 401 to a heartbeat carrying the secret
        # (`refuses_recovery_secret`), cleared by a 200 or by registering
        # again: while set, each heartbeat calls on_recovery_secret_refused,
        # which keeps its own waits.
        self._secret_refused = False
        # Called at each heartbeat the server answers that it has no such
        # agent (its 404 marked agent-unknown: deleted, or its database
        # reset): set by the agent, which registers again under its backoff
        # and keeps its credentials until the server takes the registration.
        self.on_agent_unknown: Callable[[], Awaitable[bool]] | None = None
        # The server's word on whether the agent may run anything: each
        # heartbeat's answer moves it (set by the agent, shared with the
        # checks fetch and the job processor).
        self.admission = Admission()

        # Agent state (updated by parent)
        self.hostname: str | None = None
        self.ip_address: str | None = None
        self.checks: list[BaseCheck] = []
        self.result_queue: asyncio.Queue[dict[str, Any]] | None = None
        self.semaphore: asyncio.Semaphore | None = None

    async def send_heartbeat(self) -> None:
        """Send periodic heartbeat to server with agent health metrics."""
        self.logger.info("Starting heartbeat sender")

        agent_id = self.config.get("agent_id")
        if not agent_id:
            self.logger.warning("No agent_id configured, heartbeat disabled")
            return

        heartbeat_url = server_api.heartbeat_url(self.config)

        try:
            while not self._stop.is_set():
                try:
                    # Calculate uptime
                    uptime_seconds = int(time.time() - self.metrics["start_time"])

                    # Get CPU, memory, and reporter metrics (run in thread pool to avoid blocking)
                    try:
                        loop = asyncio.get_event_loop()

                        def get_system_metrics() -> tuple[float, int]:
                            # Use 5-second interval for accurate CPU measurement
                            # (heartbeat runs every 60s, so this is non-blocking)
                            cpu = self.process.cpu_percent(interval=5.0)
                            mem = self.process.memory_info()
                            return cpu, int(mem.rss / 1024 / 1024)

                        # Run both system metrics and reporter metrics in thread pool
                        cpu_percent, memory_mb = await loop.run_in_executor(
                            None, get_system_metrics
                        )
                        reporter_metrics = (
                            await loop.run_in_executor(None, self.reporter.get_metrics)
                            if hasattr(self.reporter, "get_metrics")
                            else {}
                        )
                    except Exception:
                        self.logger.warning(
                            "Failed to get system metrics", exc_info=True
                        )
                        cpu_percent = None
                        memory_mb = None
                        reporter_metrics = {}

                    # Get job queue stats
                    job_stats = self.job_processor.get_stats()

                    # Get resource monitoring metrics
                    resource_metrics = {}
                    if self.config.get("resource_monitoring_enabled", True):
                        try:
                            proc = psutil.Process()
                            fd_count = proc.num_fds()
                            fd_soft_limit, _ = sys_resource.getrlimit(
                                sys_resource.RLIMIT_NOFILE
                            )
                            children = proc.children(recursive=True)
                            resource_metrics = {
                                "open_file_descriptors": fd_count,
                                "fd_limit_soft": fd_soft_limit,
                                "fd_usage_percent": round(
                                    (fd_count / fd_soft_limit) * 100, 1
                                ),
                                "subprocess_count": len(children),
                            }
                        # swallowed-exceptions: the heartbeat loop must outlive a transient server or network error, or the agent goes silent permanently
                        except Exception:
                            self.logger.debug(
                                "Could not get resource metrics", exc_info=True
                            )

                    # Build heartbeat payload
                    heartbeat = {
                        # Read per beat: a re-registration (orphaned agent, or
                        # credentials from before recovery secrets) gives the
                        # agent a new id while this loop runs.
                        "agent_id": str(self.config.get("agent_id") or agent_id),
                        "timestamp": datetime.now(UTC).isoformat(),
                        "hostname": self.hostname,
                        "ip_address": self.ip_address,
                        "version": os.getenv("APP_VERSION", "dev"),
                        "uptime_seconds": uptime_seconds,
                        "status": "online" if self.running else "offline",
                        # The server stores these only while the agent is
                        # pending (a suggestion for the admin approving it);
                        # after approval tags are admin-managed.
                        "tags": self.config.get("tags", []),
                        # Check stats
                        "checks_total": len(self.checks),
                        "checks_active": len(
                            [t for t in asyncio.all_tasks() if "run_check" in str(t)]
                        ),
                        "checks_executed_count": self.metrics["checks_executed"],
                        "checks_succeeded_count": self.metrics["checks_succeeded"],
                        "checks_failed_count": self.metrics["checks_failed"],
                        # Performance metrics
                        "cpu_percent": cpu_percent,
                        "memory_mb": memory_mb,
                        "queue_depth": (
                            self.result_queue.qsize() if self.result_queue else 0
                        ),
                        "queue_max_size": self.metrics["result_queue_max_size"],
                        # Config state
                        "config_version": self.config_version,
                        "baseline_checks_count": len(self.checks),
                        "remote_checks_count": 0,
                        # Job queue stats
                        "jobs_pending": job_stats.get("jobs_pending", 0),
                        "jobs_running": job_stats.get("jobs_running", 0),
                        "jobs_completed_since_last": job_stats.get(
                            "jobs_completed_since_last", 0
                        ),
                        "jobs_failed_since_last": job_stats.get(
                            "jobs_failed_since_last", 0
                        ),
                        # Error tracking
                        "errors_since_last_heartbeat": 0,
                        "warnings_since_last_heartbeat": 0,
                        "last_error_message": None,
                        "server_unreachable_count": reporter_metrics.get(
                            "failed_batches", 0
                        ),
                        # Reporter backlog metrics
                        "stored_reports_count": reporter_metrics.get(
                            "stored_reports_count", 0
                        ),
                        "stored_reports_oldest_timestamp": reporter_metrics.get(
                            "stored_reports_oldest_timestamp"
                        ),
                        # Batches the server refused as invalid (dead-lettered)
                        "dead_letter_count": reporter_metrics.get(
                            "dead_letter_count", 0
                        ),
                        # Resource monitoring
                        "open_file_descriptors": resource_metrics.get(
                            "open_file_descriptors"
                        ),
                        "fd_limit_soft": resource_metrics.get("fd_limit_soft"),
                        "fd_usage_percent": resource_metrics.get("fd_usage_percent"),
                        "subprocess_count": resource_metrics.get("subprocess_count"),
                    }

                    # Send heartbeat
                    headers = self._auth_headers()
                    response = await server_client().post(
                        heartbeat_url,
                        json=heartbeat,
                        headers=headers,
                        timeout=10.0,
                    )

                    if response.status_code == 200:
                        self.metrics["heartbeats"] += 1
                        self.last_heartbeat_time = time.time()

                        # Parse heartbeat response
                        try:
                            response_data = protocol_response_data(response.json())

                            # Not while its own key is refused: an agent that
                            # cannot authenticate reads unhealthy, though the
                            # server answers its recovery secret.
                            refused = self._own_key_refused(
                                response_data,
                                sent_secret="X-Agent-Recovery-Secret" in headers,
                            )
                            if refused:
                                self._note_key_refused()
                            elif refused is False:
                                self.key_refused = False
                                _stamp_liveness()
                                # A recovered key the disk refused is saved
                                # once it can be.
                                self.credentials.retry_unsaved()

                            # Update intervals if provided
                            new_heartbeat_interval = response_data.get(
                                "heartbeat_interval", self.heartbeat_interval
                            )
                            if new_heartbeat_interval != self.heartbeat_interval:
                                self.logger.info(
                                    "Updating heartbeat_interval",
                                    extra={
                                        "from_seconds": self.heartbeat_interval,
                                        "to_seconds": new_heartbeat_interval,
                                    },
                                )
                                self.heartbeat_interval = new_heartbeat_interval

                            # Update reporter configuration if provided
                            self._update_reporter_config(response_data)

                            # Update performance tuning configuration if provided
                            self._update_performance_config(response_data)

                            # Update logging configuration if provided
                            self._update_logging_config(response_data)

                            # The SSRF policy every check enforces
                            apply_server_policy(response_data)

                            # The server's word on whether the agent may
                            # run anything (a held agent whose key was
                            # regenerated hears it here, through its secret).
                            status = response_data.get("approval_status")
                            if status == "active":
                                if self.admission.admit():
                                    # Fetch the checks at once.
                                    self.last_check_sync = float("-inf")
                            elif isinstance(status, str):
                                self.admission.hold(
                                    f"its heartbeat is answered {status}"
                                )
                            if not self.admission.held:
                                # Recover the agent's key first if it needs
                                # one, so the checks below are fetched with it.
                                await self._handle_agent_approval(response_data)

                                # Re-fetch the checks if their version changed
                                # or a sync is due
                                await self._sync_checks(response_data)

                            # Process incoming jobs: none runs while the
                            # server holds the agent out (a refusal while
                            # syncing included); each is reported failed
                            # once it admits the agent again.
                            jobs: list[dict[str, Any]] = response_data.get("jobs", [])
                            if jobs:
                                self.logger.info(
                                    "Received jobs from server",
                                    extra={"job_count": len(jobs)},
                                )
                                if self.admission.held:
                                    self.job_processor.drop(jobs)
                                else:
                                    await self.job_processor.enqueue_jobs(jobs)
                            if not self.admission.held:
                                await self.job_processor.report_dropped()

                            self.logger.debug(
                                "Heartbeat sent successfully",
                                extra={
                                    "uptime_seconds": uptime_seconds,
                                    "config_version": self.config_version,
                                    "job_count": len(jobs),
                                },
                            )
                        # swallowed-exceptions: the heartbeat loop must outlive a transient server or network error, or the agent goes silent permanently
                        except Exception:
                            self.logger.warning(
                                "Failed to parse heartbeat response",
                                exc_info=True,
                            )
                    else:
                        self.logger.warning(
                            "Heartbeat failed",
                            extra={
                                "status_code": response.status_code,
                                "response_text": response.text,
                            },
                        )
                        self._read_refusal(response, headers)
                        if server_refused(response):
                            self.admission.hold(
                                f"its heartbeat is refused {response.status_code}"
                            )
                        if names_agent_unknown(response):
                            await self._register_again_when_unknown()

                    if response.status_code == 200:
                        self._secret_refused = False
                    await self._register_again_if_refused()

                except httpx.RequestError:
                    self.logger.warning("Failed to send heartbeat", exc_info=True)
                # swallowed-exceptions: the heartbeat loop must outlive a transient server or network error, or the agent goes silent permanently
                except Exception:
                    self.logger.exception("Error sending heartbeat")

                # Wait out heartbeat_interval, or less if stop() is called.
                # swallowed-exceptions: the timeout IS the interval elapsing (the
                # normal way round the loop); nothing is skipped.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self.heartbeat_interval
                    )

        except asyncio.CancelledError:
            pass
        # swallowed-exceptions: the heartbeat loop must outlive a transient server or network error, or the agent goes silent permanently
        except Exception:
            self.logger.exception("Unhandled exception in heartbeat sender")

        self.logger.info("Heartbeat sender stopped")

    def _update_reporter_config(self, response_data: dict[str, Any]) -> None:
        """Update reporter configuration from heartbeat response."""
        reporter_updates = {}

        if (
            "report_interval" in response_data
            and response_data["report_interval"] is not None
        ):
            new_val = response_data["report_interval"]
            if new_val != self.reporter.report_interval:
                self.logger.info(
                    "Updating report_interval",
                    extra={
                        "from_seconds": self.reporter.report_interval,
                        "to_seconds": new_val,
                    },
                )
                self.reporter.report_interval = new_val
                reporter_updates["report_interval"] = new_val

        if (
            "report_batch_size" in response_data
            and response_data["report_batch_size"] is not None
        ):
            new_val = response_data["report_batch_size"]
            if new_val != self.reporter.batch_size:
                self.logger.info(
                    "Updating report_batch_size",
                    extra={"from_value": self.reporter.batch_size, "to_value": new_val},
                )
                self.reporter.batch_size = new_val
                reporter_updates["report_batch_size"] = new_val

        if (
            "report_max_files_per_batch" in response_data
            and response_data["report_max_files_per_batch"] is not None
        ):
            new_val = response_data["report_max_files_per_batch"]
            if new_val != self.reporter.max_files_per_batch:
                self.logger.info(
                    "Updating report_max_files_per_batch",
                    extra={
                        "from_value": self.reporter.max_files_per_batch,
                        "to_value": new_val,
                    },
                )
                self.reporter.max_files_per_batch = new_val
                reporter_updates["report_max_files_per_batch"] = new_val

        if (
            "report_process_interval" in response_data
            and response_data["report_process_interval"] is not None
        ):
            new_val = response_data["report_process_interval"]
            if new_val != self.reporter.process_interval:
                self.logger.info(
                    "Updating report_process_interval",
                    extra={
                        "from_seconds": self.reporter.process_interval,
                        "to_seconds": new_val,
                    },
                )
                self.reporter.process_interval = new_val
                reporter_updates["report_process_interval"] = new_val

        if (
            "report_max_queue_size" in response_data
            and response_data["report_max_queue_size"] is not None
        ):
            new_val = response_data["report_max_queue_size"]
            if new_val != self.reporter.max_queue_size:
                self.logger.info(
                    "Updating report_max_queue_size",
                    extra={
                        "from_value": self.reporter.max_queue_size,
                        "to_value": new_val,
                    },
                )
                self.reporter.max_queue_size = new_val
                reporter_updates["report_max_queue_size"] = new_val

        if (
            "report_backpressure_threshold" in response_data
            and response_data["report_backpressure_threshold"] is not None
        ):
            new_val = response_data["report_backpressure_threshold"]
            if new_val != self.reporter.backpressure_threshold:
                self.logger.info(
                    "Updating report_backpressure_threshold",
                    extra={
                        "from_value": self.reporter.backpressure_threshold,
                        "to_value": new_val,
                    },
                )
                self.reporter.backpressure_threshold = new_val
                reporter_updates["report_backpressure_threshold"] = new_val

    def _update_performance_config(self, response_data: dict[str, Any]) -> None:
        """Update performance tuning configuration from heartbeat response."""
        if (
            "max_concurrent_checks" in response_data
            and response_data["max_concurrent_checks"] is not None
        ):
            new_val = response_data["max_concurrent_checks"]
            if new_val != self.max_concurrent_checks:
                self.logger.info(
                    "Updating max_concurrent_checks",
                    extra={
                        "from_value": self.max_concurrent_checks,
                        "to_value": new_val,
                    },
                )
                # Update the semaphore by recreating it
                if self.semaphore:
                    self.semaphore = asyncio.Semaphore(new_val)
                self.max_concurrent_checks = new_val

        if (
            "watchdog_interval" in response_data
            and response_data["watchdog_interval"] is not None
        ):
            new_val = response_data["watchdog_interval"]
            if new_val != self.watchdog_interval:
                self.logger.info(
                    "Updating watchdog_interval",
                    extra={
                        "from_seconds": self.watchdog_interval,
                        "to_seconds": new_val,
                    },
                )
                self.watchdog_interval = new_val

        if (
            "watchdog_stall_threshold" in response_data
            and response_data["watchdog_stall_threshold"] is not None
        ):
            new_val = response_data["watchdog_stall_threshold"]
            if new_val != self.watchdog_stall_threshold:
                self.logger.info(
                    "Updating watchdog_stall_threshold",
                    extra={
                        "from_value": self.watchdog_stall_threshold,
                        "to_value": new_val,
                    },
                )
                self.watchdog_stall_threshold = new_val

    def _update_logging_config(self, response_data: dict[str, Any]) -> None:
        """Update logging configuration from heartbeat response."""
        if "log_level" in response_data and response_data["log_level"] is not None:
            new_level = response_data["log_level"].upper()
            current_level = logging.getLevelName(self.logger.level)
            if new_level != current_level:
                self.logger.info(
                    "Updating log_level",
                    extra={"from_level": current_level, "to_level": new_level},
                )
                # Update logger level
                numeric_level = getattr(logging, new_level, None)
                if isinstance(numeric_level, int):
                    self.logger.setLevel(numeric_level)
                    # Also update root logger
                    logging.getLogger().setLevel(numeric_level)
                else:
                    self.logger.warning(
                        "Invalid log level",
                        extra={"new_level": new_level},
                    )

    async def _sync_checks(self, response_data: dict[str, Any]) -> None:
        """Re-fetch the checks when the server's version of this agent's check
        list changes, or once `check_sync_interval` has passed since the last load.

        The first version sets the baseline (the checks were just loaded at
        startup); any later change reloads, None included, since a None from
        a server means the agent's list changed as surely as a new digest. The
        interval is the server's (the agent's own, else the server default),
        checked at each heartbeat, so a sync is at most one heartbeat late.
        """
        interval = response_data.get("check_sync_interval")
        if (
            isinstance(interval, int)
            and not isinstance(interval, bool)
            and interval > 0
        ):
            if interval != self.check_sync_interval:
                self.logger.info(
                    "Updating check_sync_interval",
                    extra={
                        "from_seconds": self.check_sync_interval,
                        "to_seconds": interval,
                    },
                )
            self.check_sync_interval = interval

        reason: str | None = None
        if "config_version" in response_data:
            config_version = response_data["config_version"]
            if not self.config_version_known:
                self.config_version = config_version
                self.config_version_known = True
                self.logger.debug(
                    "Initial config version set",
                    extra={"config_version": config_version},
                )
            elif config_version != self.config_version:
                self.logger.info(
                    "Config version changed - reloading checks",
                    extra={
                        "from_version": self.config_version,
                        "to_version": config_version,
                    },
                )
                # Store the new version before reloading so load_checks saves with correct version
                self.config_version = config_version
                reason = "config version changed"
        if (
            reason is None
            and time.monotonic() - self.last_check_sync >= self.check_sync_interval
        ):
            reason = "check sync interval"

        if reason is None or self.on_config_reload is None:
            return
        if not await self.on_config_reload():
            # Not served (the cache, or nothing): fetch again at the next
            # heartbeat, not a whole sync interval later.
            self.last_check_sync = float("-inf")
            return
        self.last_check_sync = time.monotonic()
        self.logger.info(
            "Reloaded checks from server",
            extra={"check_count": len(self.checks), "reason": reason},
        )

    def _own_key_refused(
        self, response_data: dict[str, Any], *, sent_secret: bool
    ) -> bool | None:
        """Whether the server, answering this heartbeat, no longer accepts the
        agent's own key (an operator regenerated it); None when the answer
        does not say.

        While the server takes the key the heartbeat carries the key alone,
        so its 200 is the key's. Once the server's marked refusal refused the
        key the heartbeat carries the secret too, and the server answers by
        the secret with `agent_key_accepted` false. An answer to the secret
        without that field is not one this agent's server sends: it settles
        nothing, and the refusal stands.
        """
        if not self.credentials.api_key:
            return False
        accepted = response_data.get("agent_key_accepted")
        if isinstance(accepted, bool):
            return not accepted
        if not sent_secret:
            # The key alone authenticated this heartbeat.
            return False
        return None

    def _note_key_refused(self) -> None:
        """Mark the agent's key refused: from the next heartbeat on it carries
        the recovery secret, which an approved agent recovers a key with."""
        if not self.key_refused:
            self.logger.warning(
                "The server no longer accepts this agent's key (regenerated "
                "or revoked): proving its recovery secret to recover a new one"
            )
        self.key_refused = True

    def _read_refusal(self, response: httpx.Response, headers: dict[str, str]) -> None:
        """Read a heartbeat that was not answered 200.

        Only the server's marked refusal says anything about the agent's
        credentials (`is_marked_refusal`). Any other answer, an unmarked 401
        or 403 among them (a proxy's, a gateway's, a server from before the
        mark), is temporary: nothing changes, and the next heartbeat goes out
        at the usual interval. The server's refusal of the key alone
        (`refuses_agent_key`) makes the next heartbeat prove the recovery
        secret. Its refusal of the secret (`refuses_recovery_secret`: a
        Revoke voids it) makes the agent ask recover-key once, and refused
        there the same way register again (`_register_again_if_refused`).
        """
        if not is_marked_refusal(response):
            return
        if "X-Agent-Recovery-Secret" not in headers:
            # The key alone was sent, so a refusal of the key it carried is
            # a refusal of the agent's key, whatever the server named it (a
            # server of the previous release names it the registration key).
            if self.credentials.api_key and (
                refuses_agent_key(response) or refuses_registration_key(response)
            ):
                self._note_key_refused()
                self._log_unrecoverable_refusal()
            return
        if refuses_recovery_secret(response):
            self._secret_refused = True

    async def _register_again_if_refused(self) -> None:
        """While the server refuses the recovery secret, ask the agent to
        recover or register again; it holds its own waits between tries."""
        if not self._secret_refused or not self.on_recovery_secret_refused:
            return
        if await self.on_recovery_secret_refused():
            # Registered again: a new agent, pending, with no key yet.
            self._secret_refused = False
            self.key_refused = False

    async def _register_again_when_unknown(self) -> None:
        """The server has no such agent (its marked 404): ask the agent to
        register again. It holds its own backoff, and keeps the credentials
        until the server takes the registration, so a failed one is tried
        again at a later heartbeat. A 404 without the mark never comes here."""
        # Its checks are dropped (the agent's callback), and fetched again
        # at the first heartbeat the server answers 200.
        self.last_check_sync = float("-inf")
        if not self.on_agent_unknown:
            return
        if await self.on_agent_unknown():
            # Registered again: a new agent, pending, with no key yet.
            self._secret_refused = False
            self.key_refused = False

    async def _handle_agent_approval(self, response_data: dict[str, Any]) -> None:
        """Retrieve the agent's own key when the server says it needs one.

        That is an approved agent with no key yet, or one whose key the
        server no longer accepts (`key_refused`). Recovery keeps its own
        back-off.
        """
        if response_data.get("approval_status") != "active":
            return
        if self.credentials.api_key and not self.key_refused:
            return
        self.logger.info("Agent approved! Retrieving agent-specific API key...")
        # Call the callback to handle approval (will update HTTP clients)
        if not self.on_agent_approved:
            return
        if await self.on_agent_approved():
            # The next heartbeat sends the new key: _auth_headers() reads it
            # from config on every request. The checks are fetched again now,
            # with it: any fetched since the refusal went out without it.
            self.key_refused = False
            self.last_check_sync = float("-inf")
            self.logger.info("Agent-specific key retrieved successfully")
        else:
            self.logger.warning(
                "Agent approved but its agent-specific key was not "
                "retrieved: the key recovery log line says why, and "
                "whether it is asked again or needs a restart"
            )

    def _log_unrecoverable_refusal(self) -> None:
        """Say once that a refused key cannot be recovered without a secret.

        An agent holding a recovery secret proves it at the next heartbeat.
        One without a secret (registered before secrets existed) has nothing
        to prove itself with.
        """
        if (
            not self.credentials.api_key
            or self.credentials.recovery_secret
            or self._unrecoverable_logged
        ):
            return
        self._unrecoverable_logged = True
        self.logger.error(
            "The server refused this agent's key, and the agent holds no "
            "recovery secret to recover a new one: delete its credentials "
            "file and restart it to register again, then approve the new agent"
        )

    def _auth_headers(self) -> dict[str, str]:
        """The headers that authenticate a heartbeat with the agent's CURRENT credentials.

        The Authorization header carries the agent's own key once it has one,
        until then the registration key. The agent's recovery secret (header
        X-Agent-Recovery-Secret), issued to it alone at registration, rides
        only while the agent has no key the server takes: before its key is
        issued (it is what the server checks then), and after the server
        refused the key. While the server accepts the key the secret never
        leaves the agent. Read per request, so a key issued on approval is
        sent from the next heartbeat on without rebuilding anything.
        """
        headers: dict[str, str] = {}
        auth_key = self.config.get("auth_key")
        if auth_key:
            headers["Authorization"] = f"Bearer {auth_key}"
        if self.credentials.recovery_secret and (
            not self.credentials.api_key or self.key_refused
        ):
            headers["X-Agent-Recovery-Secret"] = self.credentials.recovery_secret
        return headers

    def start(self) -> None:
        """Start the heartbeat sender."""
        self.running = True
        self._stop.clear()

    def stop(self) -> None:
        """Stop the heartbeat sender; a loop waiting out its interval wakes now."""
        self.running = False
        self._stop.set()

    async def send_shutdown_heartbeat(self, run_id: str) -> None:
        """
        Send a final shutdown heartbeat to the server.

        Args:
            run_id: Unique run ID for this agent instance
        """
        agent_id = self.config.get("agent_id")
        if not agent_id:
            self.logger.warning(
                "No agent_id configured, cannot send shutdown heartbeat"
            )
            return

        heartbeat_url = server_api.heartbeat_url(self.config)

        try:
            # Calculate final uptime
            uptime_seconds = int(time.time() - self.metrics["start_time"])

            # Build shutdown heartbeat payload
            heartbeat = {
                "agent_id": str(agent_id),
                "timestamp": datetime.now(UTC).isoformat(),
                "hostname": self.hostname,
                "ip_address": self.ip_address,
                "version": os.getenv("APP_VERSION", "dev"),
                "uptime_seconds": uptime_seconds,
                "status": "offline",
                "tags": self.config.get("tags", []),
                # Check stats
                "checks_total": len(self.checks),
                "checks_active": 0,  # Shutdown - no checks running
                "checks_executed_count": self.metrics["checks_executed"],
                "checks_succeeded_count": self.metrics["checks_succeeded"],
                "checks_failed_count": self.metrics["checks_failed"],
                # Performance metrics
                "cpu_percent": None,
                "memory_mb": None,
                "queue_depth": self.result_queue.qsize() if self.result_queue else 0,
                "queue_max_size": self.metrics["result_queue_max_size"],
                # Config state
                "config_version": self.config_version,
                "baseline_checks_count": len(self.checks),
                "remote_checks_count": 0,
                # Job queue stats
                "jobs_pending": 0,
                "jobs_running": 0,
                "jobs_completed_since_last": 0,
                "jobs_failed_since_last": 0,
                # Error tracking
                "errors_since_last_heartbeat": 0,
                "warnings_since_last_heartbeat": 0,
                "last_error_message": None,
                "server_unreachable_count": 0,
                # Reporter backlog metrics
                "stored_reports_count": 0,
                "stored_reports_oldest_timestamp": None,
                # Resource monitoring
                "open_file_descriptors": None,
                "fd_limit_soft": None,
                "fd_usage_percent": None,
                "subprocess_count": None,
                # Shutdown tracking (NEW)
                "is_shutdown": True,
                "agent_run_id": run_id,
                "heartbeats_total": self.metrics["heartbeats"],
            }

            # Send shutdown heartbeat
            self.logger.info(
                "Sending shutdown heartbeat",
                extra={
                    "uptime_seconds": uptime_seconds,
                    "heartbeats_total": self.metrics["heartbeats"],
                },
            )
            response = await server_client().post(
                heartbeat_url,
                json=heartbeat,
                headers=self._auth_headers(),
                timeout=10.0,
            )

            if response.status_code == 200:
                self.logger.info("Shutdown heartbeat sent successfully")
            else:
                self.logger.warning(
                    "Shutdown heartbeat failed",
                    extra={
                        "status_code": response.status_code,
                        "response_text": response.text,
                    },
                )
        except httpx.RequestError:
            self.logger.warning("Failed to send shutdown heartbeat", exc_info=True)
        # swallowed-exceptions: the heartbeat loop must outlive a transient server or network error, or the agent goes silent permanently
        except Exception:
            self.logger.exception("Error sending shutdown heartbeat")
