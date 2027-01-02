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
from app.agent.error_counts import ErrorCounts
from app.agent.features import agent_features
from app.agent.http_client import (
    is_marked_refusal,
    names_agent_unknown,
    refuses_agent_key,
    refuses_recovery_secret,
    refuses_registration_key,
    server_client,
    server_refused,
)
from app.checks._process_limit import memory, processes
from app.checks._ssrf_policy import apply_server_policy
from app.core.telemetry import create_client_span, spanned
from app.shared.agent_protocol import response_data as protocol_response_data
from app.shared.logger import get_logger

if TYPE_CHECKING:
    from app.agent.check_executor import CheckExecutor
    from app.agent.credentials import AgentCredentials
    from app.agent.health import HealthMonitor
    from app.agent.job_processor import JobProcessor
    from app.agent.reporter import Reporter
    from app.agent.server_watch import ServerWatch
    from app.checks.base import BaseCheck

logger = get_logger("luxswirl.agent.heartbeat")


# Liveness stamp read by the Docker HEALTHCHECK (scripts/healthcheck.py alive). Written only on a
# heartbeat the server ACCEPTED, so a wedged agent stops stamping and reads unhealthy even
# though its process is still alive. While the loop waits for its next heartbeat it stamps
# again every STAMP_EVERY_SECONDS: the server can set an interval longer than the HEALTHCHECK allows.
# A fixed path: the image's HEALTHCHECK names it (apps/agent/Dockerfile).
HEALTH_FILE = Path("/app/data/agent_health")
STAMP_EVERY_SECONDS = 60.0

_MIB = 1024 * 1024
# What the watch says of a server that takes no connection.
_NO_CONNECTION = "no connection to it could be made"

# How long the last heartbeat may take: a stop has Docker's 10 s in all, and the
# results still held are sent or stored after it.
SHUTDOWN_HEARTBEAT_SECONDS = 3.0
# How long any other may take, from its connection to the end of its answer.
HEARTBEAT_SECONDS = 20.0
# How long a stop waits to read what is still on disk before it says it is stopping.
STORED_FIGURES_SECONDS = 0.5
# What the server keeps of an agent's store, by its heartbeat's fields.
STORED_FIGURES = (
    "stored_reports_count",
    "stored_reports_oldest_timestamp",
    "dead_letter_count",
    "dead_letters_ever",
)


def _stamp_liveness() -> None:
    """Record a successful heartbeat for the container health check (best-effort)."""
    try:
        HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        HEALTH_FILE.write_text(str(time.time()))
    except (
        OSError
    ) as exc:  # a read-only/missing volume must never kill the heartbeat loop
        logger.debug("Could not write liveness stamp", extra={"error": exc})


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
        # What each setting the server has given was before it: a cleared one
        # goes back to it.
        self._started_with: dict[str, Any] = {}

        # Config version tracking: the version of the checks the agent has, as
        # their list said it (`checks_loaded`), else as the first heartbeat
        # response does. Any other version (to or from None too) reloads.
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

        # Told what the server answers a heartbeat (set by the agent).
        self.on_answer: Callable[[dict[str, Any]], None] | None = None

        # Judges the server by how each heartbeat goes, in an agent that watches it
        # (set by the agent); None in any other.
        self.watch: ServerWatch | None = None

        # What the stop said is on disk, once the server took it.
        self._said_stored: dict[str, Any] | None = None

        # What the agent logged of errors and warnings, said by each heartbeat.
        self.error_counts = ErrorCounts()

        # Agent state (updated by parent)
        self.run_id: str | None = None
        self.hostname: str | None = None
        self.ip_address: str | None = None
        self.checks: list[BaseCheck] = []
        self.result_queue: asyncio.Queue[dict[str, Any]] | None = None
        # What the server's settings for the checks and the watchdog apply to.
        self.check_executor: CheckExecutor | None = None
        self.health_monitor: HealthMonitor | None = None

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
                stamped = False
                try:
                    # Calculate uptime
                    uptime_seconds = int(time.monotonic() - self.metrics["start_time"])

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

                    # Stopped while it measured: the shutdown heartbeat is
                    # this agent's last word.
                    if self._stop.is_set():
                        break

                    # Build heartbeat payload
                    logged = self.error_counts.now()
                    heartbeat = {
                        # Read per beat: a re-registration (orphaned agent, or
                        # credentials from before recovery secrets) gives the
                        # agent a new id while this loop runs.
                        "agent_id": str(self.config.get("agent_id") or agent_id),
                        "features": agent_features(self.config),
                        # Told apart from the run after it: one the server
                        # reads only after this run's stop changes nothing.
                        "agent_run_id": self.run_id,
                        "timestamp": datetime.now(UTC).isoformat(),
                        "hostname": self.hostname,
                        "ip_address": self.ip_address,
                        "version": os.getenv("APP_VERSION", "dev"),
                        "uptime_seconds": uptime_seconds,
                        "status": "online",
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
                        "running_job_ids": job_stats.get("running_job_ids", []),
                        # Error tracking
                        **self.error_counts.since_told(logged),
                        "server_unreachable_count": reporter_metrics.get(
                            "failed_batches", 0
                        ),
                        # The batches on its disk, unsent or refused as invalid
                        # (dead-lettered); left out when that is not known, and
                        # the server keeps what it knew
                        **{
                            figure: reporter_metrics[figure]
                            for figure in STORED_FIGURES
                            if figure in reporter_metrics
                        },
                        # Resource monitoring
                        "open_file_descriptors": resource_metrics.get(
                            "open_file_descriptors"
                        ),
                        "fd_limit_soft": resource_metrics.get("fd_limit_soft"),
                        "fd_usage_percent": resource_metrics.get("fd_usage_percent"),
                        "subprocess_count": resource_metrics.get("subprocess_count"),
                        **self._container_processes(),
                        **self._container_memory(),
                        **self._watch_figures(),
                    }

                    # Send heartbeat
                    headers = self._auth_headers()
                    response = await self._send_watched(
                        heartbeat_url, heartbeat, headers
                    )

                    if response.status_code == 200:
                        self.error_counts.told(logged)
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
                                stamped = True
                                # A recovered key the disk refused is saved
                                # once it can be.
                                self.credentials.retry_unsaved()

                            # The settings an operator gives this agent
                            self._apply_settings(response_data)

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

                            # Jobs it runs that were cancelled or deleted
                            # (left out by an older server).
                            if cancelled := response_data.get("cancelled_job_ids"):
                                self.job_processor.cancel_jobs(cancelled)

                            if self.on_answer is not None:
                                self.on_answer(response_data)

                            # Process incoming jobs: none runs while the
                            # server holds the agent out (a refusal while
                            # syncing included); the server fails them.
                            jobs: list[dict[str, Any]] = response_data.get("jobs", [])
                            if jobs:
                                self.logger.info(
                                    "Received jobs from server",
                                    extra={"job_count": len(jobs)},
                                )
                                if not self.admission.held:
                                    await self.job_processor.enqueue_jobs(jobs)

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

                await self._wait_for_next(alive=stamped)

        except asyncio.CancelledError:
            pass
        # swallowed-exceptions: the heartbeat loop must outlive a transient server or network error, or the agent goes silent permanently
        except Exception:
            self.logger.exception("Unhandled exception in heartbeat sender")

        self.logger.info("Heartbeat sender stopped")

    @staticmethod
    @spanned(operation="heartbeat")
    async def _send(
        url: str, heartbeat: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> httpx.Response:
        """Send one heartbeat."""
        with create_client_span("HeartbeatSender", "post_heartbeat"):
            return await server_client().post(
                url, json=heartbeat, headers=headers, timeout=timeout
            )

    async def _send_watched(
        self, url: str, heartbeat: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        """Send one heartbeat, and tell the watch, where there is one, how it went.

        Raises:
            httpx.RequestError: It got no answer, or none within `HEARTBEAT_SECONDS`.
        """
        began = self.watch.clock() if self.watch else 0.0
        try:
            async with asyncio.timeout(HEARTBEAT_SECONDS):
                response = await self._send(url, heartbeat, headers, 10.0)
        except TimeoutError as error:
            self._tell_missed(began, "it did not answer in time")
            raise httpx.ReadTimeout("The heartbeat took too long") from error
        except httpx.TimeoutException as error:
            connecting = isinstance(error, httpx.ConnectTimeout)
            self._tell_missed(
                began, _NO_CONNECTION if connecting else "it did not answer in time"
            )
            raise
        except httpx.RequestError as error:
            lost = not isinstance(error, httpx.ConnectError)
            self._tell_missed(
                began, "the connection to it was lost" if lost else _NO_CONNECTION
            )
            raise
        self._tell_watch(response, began)
        return response

    def _tell_missed(self, began: float, why: str) -> None:
        if self.watch is not None:
            self.watch.missed(began, why)

    def _tell_watch(self, response: httpx.Response, began: float) -> None:
        """What an answer says of the server: only one that took the heartbeat is a
        good one, and only the server's own refusal says that it is there."""
        if self.watch is None:
            return
        if server_refused(response):
            self.watch.refused()
        elif response.status_code != 200:
            self.watch.missed(began, f"it answered HTTP {response.status_code}")
        else:
            try:
                answer = protocol_response_data(response.json())
            except ValueError:
                self.watch.missed(began, "its answer could not be read")
            else:
                self.watch.answered(answer)

    def _watch_figures(self) -> dict[str, Any]:
        """How this agent watches the server; nothing in one that does not."""
        return {"server_watch": self.watch.figures()} if self.watch else {}

    async def _wait_for_next(self, *, alive: bool) -> None:
        """Wait out heartbeat_interval, or less if stop() is called, keeping the
        liveness stamp fresh when the last heartbeat was accepted (`alive`)."""
        wait = float(self.heartbeat_interval)
        if self.watch is not None:
            wait = min(wait, self.watch.next_beat_within())
        until = time.monotonic() + wait
        while (left := until - time.monotonic()) > 0:
            # swallowed-exceptions: the timeout IS the wait elapsing (the normal
            # way round the loop); nothing is skipped.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop.wait(), min(left, STAMP_EVERY_SECONDS)
                )
            if self._stop.is_set():
                return
            if alive and left > STAMP_EVERY_SECONDS:
                _stamp_liveness()

    def _apply_settings(self, response_data: dict[str, Any]) -> None:
        """Apply the settings a heartbeat's answer carries, each where it is used.

        A null is a setting the operator cleared: it goes back to the value the
        agent started with, its own configuration's. A setting the answer leaves
        out (an older server's) is left as it is. `check_sync_interval`
        is read by `_sync_checks`: the server sends its default for a cleared one.
        """
        places: dict[str, tuple[object, str]] = {
            "heartbeat_interval": (self, "heartbeat_interval"),
            "report_interval": (self.reporter, "report_interval"),
            "report_batch_size": (self.reporter, "batch_size"),
            "report_max_files_per_batch": (self.reporter, "max_files_per_batch"),
            "report_process_interval": (self.reporter, "process_interval"),
            "report_max_queue_size": (self.reporter, "max_queue_size"),
            "report_backpressure_threshold": (self.reporter, "backpressure_threshold"),
            "max_concurrent_checks": (self.check_executor, "max_concurrent_checks"),
            "watchdog_interval": (self.health_monitor, "watchdog_interval"),
            "watchdog_stall_threshold": (
                self.health_monitor,
                "watchdog_stall_threshold",
            ),
        }
        for name, (user, attribute) in places.items():
            if name not in response_data or user is None:
                continue
            current = getattr(user, attribute)
            # Read before the first change: what the agent started with.
            started = self._started_with.setdefault(name, current)
            given = response_data[name]
            value = started if given is None else given
            if value != current:
                self.logger.info(
                    "Updating a setting from the server",
                    extra={
                        "setting": name,
                        "from_value": current,
                        "to_value": value,
                        "cleared": given is None,
                    },
                )
                setattr(user, attribute, value)
        if "log_level" in response_data:
            self._apply_log_level(response_data["log_level"])

    def _apply_log_level(self, given: str | None) -> None:
        """The level every logger of the agent takes from the root, or the one the
        agent started with for a null."""
        root = logging.getLogger()
        started = self._started_with.setdefault("log_level", root.level)
        level = started if given is None else getattr(logging, given.upper(), None)
        if not isinstance(level, int):
            self.logger.warning("Invalid log level", extra={"new_level": given})
        elif level != root.level:
            self.logger.info(
                "Updating a setting from the server",
                extra={
                    "setting": "log_level",
                    "from_value": logging.getLevelName(root.level),
                    "to_value": logging.getLevelName(level),
                    "cleared": given is None,
                },
            )
            root.setLevel(level)

    def checks_loaded(self, *, served: bool, version: str | None) -> None:
        """Take what the last load of the checks says of them: the `version` of the
        list the server `served`, so that a heartbeat answered with another one
        fetches again, the first included (an agent that starts fetches before the
        server counts it online, without the distributed checks that come back to
        it); and a load it did not serve is due again at the next heartbeat."""
        if not served:
            self.last_check_sync = float("-inf")
        elif version is not None:
            self.config_version = version
            self.config_version_known = True

    async def _sync_checks(self, response_data: dict[str, Any]) -> None:
        """Re-fetch the checks when the server's version of this agent's check
        list is not that of the checks it has, or once `check_sync_interval` has
        passed since the last load.

        Where the list said no version (an older server), the first heartbeat's is
        taken as its own; any later change reloads, None included, since a None
        from a server means the agent's list changed as surely as a new digest. The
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
                # Before the reload, which puts the version its list says in its place.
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

    async def _stored_figures(self) -> dict[str, Any]:
        """What this agent holds on disk as it stops. Nothing when the store cannot be
        read in time: it is not known, and the server keeps what it knew."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self.reporter.stored_figures), STORED_FIGURES_SECONDS
            )
        # swallowed-exceptions: the stop is said whether or not the store answers
        except Exception:
            self.logger.warning(
                "Could not read the stored reports while stopping", exc_info=True
            )
            return {}

    async def correct_shutdown_heartbeat(self, run_id: str, seconds: float) -> None:
        """Say the stop again, within `seconds`, when the server did not say it took
        it, or what is left on disk is no longer what it said: the stop stored the
        results the server did not take, or the replay it cut off had sent some."""
        if seconds <= 0:
            return
        figures = await self._stored_figures()
        if self._said_stored is None or (figures and figures != self._said_stored):
            await self.send_shutdown_heartbeat(run_id, seconds=seconds, stored=figures)

    @staticmethod
    def _container_processes() -> dict[str, int]:
        """What the container holds of its process limit; nothing without a limit."""
        now = processes()
        if now is None:
            return {}
        return {
            "container_processes": now.held,
            "container_process_limit": now.limit,
        }

    @staticmethod
    def _container_memory() -> dict[str, int]:
        """What the container holds of its memory limit; nothing without a limit."""
        now = memory()
        if now is None:
            return {}
        return {
            "container_memory_mb": now.held // _MIB,
            "container_memory_limit_mb": now.limit // _MIB,
        }

    async def send_shutdown_heartbeat(
        self,
        run_id: str,
        *,
        seconds: float = SHUTDOWN_HEARTBEAT_SECONDS,
        stored: dict[str, Any] | None = None,
    ) -> None:
        """
        Send a final shutdown heartbeat to the server.

        Args:
            run_id: Unique run ID for this agent instance
            seconds: How long to wait for the server
            stored: What is on disk (`_stored_figures`), read now by default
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
            uptime_seconds = int(time.monotonic() - self.metrics["start_time"])

            if stored is None:
                stored = await self._stored_figures()

            # Build shutdown heartbeat payload
            logged = self.error_counts.now()
            heartbeat = {
                "agent_id": str(agent_id),
                "features": agent_features(self.config),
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
                **self.error_counts.since_told(logged),
                "server_unreachable_count": 0,
                # What stays on disk while it is stopped
                **stored,
                # Resource monitoring
                "open_file_descriptors": None,
                "fd_limit_soft": None,
                "fd_usage_percent": None,
                "subprocess_count": None,
                # Shutdown tracking (NEW)
                "is_shutdown": True,
                "agent_run_id": run_id,
                "heartbeats_total": self.metrics["heartbeats"],
                **self._watch_figures(),
            }

            # Send shutdown heartbeat
            self.logger.info(
                "Sending shutdown heartbeat",
                extra={
                    "uptime_seconds": uptime_seconds,
                    "heartbeats_total": self.metrics["heartbeats"],
                },
            )
            response = await self._send(
                heartbeat_url,
                heartbeat,
                self._auth_headers(),
                min(seconds, SHUTDOWN_HEARTBEAT_SECONDS),
            )

            if response.status_code == 200:
                self._said_stored = stored
                self.error_counts.told(logged)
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
