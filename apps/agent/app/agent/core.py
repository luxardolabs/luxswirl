"""
LuxSwirl Agent Core - Main agent implementation for the LuxSwirl monitoring system.

This module has been refactored to use a modular architecture with focused components:
- AgentRegistration: Handles registration and authentication
- CheckManager: Manages check configurations
- CheckExecutor: Executes individual checks
- ResultProcessor: Processes and reports results
- HeartbeatSender: Communicates with server
- HealthMonitor: Monitors agent health and watchdog
- LifecycleManager: Handles shutdown and signals
"""

import asyncio
import contextlib
import platform
import signal as signals
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import psutil

from app.agent.address import configured_address
from app.agent.admission import Admission
from app.agent.check_executor import CheckExecutor
from app.agent.check_manager import CheckManager
from app.agent.check_runs import CheckRuns
from app.agent.check_slots import CheckSlots
from app.agent.credentials import AgentCredentials
from app.agent.emergency_settings import EmergencySettings
from app.agent.health import HealthMonitor
from app.agent.heartbeat import HeartbeatSender
from app.agent.http_client import aclose_all
from app.agent.job_processor import JobProcessor
from app.agent.lifecycle import LifecycleManager
from app.agent.registration import AgentRegistration
from app.agent.reporter import Reporter
from app.agent.result_processor import ResultProcessor
from app.agent.schedule import CheckSchedule
from app.agent.server_api import server_origin
from app.agent.server_watch import ServerWatch
from app.checks.base import BaseCheck
from app.core.tracing import traced
from app.shared.jobs.base import BaseJob
from app.shared.logger import get_logger

# The longest the run loop waits before it looks at the checks again, so one a
# reload brought is scheduled at once.
_LOOP_WAIT = 0.5
# How often it looks whether a stop asked for has finished.
_STOP_WAIT = 0.05


class LuxSwirlAgent:
    """Main agent class that orchestrates health check execution."""

    def __init__(
        self, config: dict[str, Any], emergency: EmergencySettings | None = None
    ):
        self.config = config
        # Fail at startup, not on the first request, on an unusable server address.
        self.config["server_url"] = server_origin(config.get("server_url", ""))
        self.logger = get_logger("luxswirl.agent")
        self.checks: list[BaseCheck] = []
        # When each check runs next, kept across reloads.
        self.schedule = CheckSchedule()

        # The registration key (LUXSWIRL_AUTH_KEY), kept apart from auth_key,
        # which becomes the agent's own key once it has one: re-registering
        # and recovering a key both need the registration key.
        self.config.setdefault("registration_key", self.config.get("auth_key", ""))

        # Load or register agent credentials
        self.credentials = AgentCredentials()
        if self.credentials.load():
            # Use loaded UUID
            self.config["agent_id"] = self.credentials.agent_id
            if self.credentials.api_key:
                self.config["auth_key"] = self.credentials.api_key
            self.logger.info(
                "Loaded agent credentials",
                extra={"agent_id": str(self.credentials.agent_id)},
            )
        else:
            self.logger.info("No credentials found - will register on startup")

        # Generate a unique run ID for this agent instance
        self.run_id = str(uuid.uuid4())

        # Concurrency control
        self.max_concurrent_checks = config.get("max_concurrent_checks", 200)
        self.semaphore = CheckSlots(self.max_concurrent_checks)
        # The limit the agent last said its checks do not fit in.
        self._too_low: int | None = None

        # Queue for collecting results
        self.result_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # Store the last state of checks
        self.last_state: dict[str, dict[str, Any]] = {}

        # Flag to control the main loop, and the stop signal its sleep polls:
        # shutdown() sets it from another task.
        self.running = False
        self._stop_requested = asyncio.Event()
        self._stopping: asyncio.Task[None] | None = None

        # Strong references to the in-flight check tasks. asyncio keeps only a
        # WEAK reference to a running task, so a bare `create_task(...)` whose
        # result nobody holds can be garbage-collected mid-await — the check
        # then silently never finishes and never reports, with no error
        # anywhere. The done-callback discards each task so the set does not
        # grow for the life of the agent.
        self._check_tasks: set[asyncio.Task[None]] = set()

        # Cache file for offline capability
        storage_path = Path(config.get("report_storage_path", "reports"))
        # swallowed-exceptions: the agent runs without a cache, as it does where one
        # cannot be written.
        try:
            storage_path.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.logger.exception(
                "Cannot make the reports directory: no check cache and no local "
                "store of unsent results",
                extra={"storage_path": str(storage_path)},
            )
        cache_file = storage_path / "checks_cache.json"

        # Internal metrics
        self.metrics = {
            "checks_executed": 0,
            "checks_succeeded": 0,
            "checks_failed": 0,
            # When it started, by a clock nobody sets: the host's may be put right later.
            "start_time": time.monotonic(),
            "result_queue_max_size": 0,
            "heartbeats": 0,
        }

        # Get agent performance config
        self.result_queue_timeout: float = config.get("result_queue_timeout", 1.0)
        self.result_processor_retry_delay: float = config.get(
            "result_processor_retry_delay", 1.0
        )
        self.shutdown_timeout: float = config.get("shutdown_timeout", 5.0)
        self.heartbeat_interval: int = config.get("heartbeat_interval", 60)
        self.watchdog_enabled: bool = config.get("watchdog_enabled", True)
        self.watchdog_interval: int = config.get("watchdog_interval", 30)
        self.watchdog_stall_threshold: int = config.get("watchdog_stall_threshold", 3)

        # Create reporter
        self.reporter = Reporter(config)

        # Create job processor
        # The server's word on whether this agent may run anything: one gate
        # the heartbeat, the checks fetch and the job processor all move.
        self.admission = Admission()
        self.job_processor = JobProcessor(config)
        self.job_processor.admission = self.admission

        # Tells the owner itself when the server is out of reach or cannot send alerts;
        # None in an agent given no way to. It goes by the heartbeats.
        self.watch: ServerWatch | None = None
        if emergency is not None:
            if config.get("enable_heartbeat", True):
                self.watch = ServerWatch(emergency, config, self.admission)
            else:
                self.logger.error(
                    "Emergency alerts are off: this agent sends no heartbeats to "
                    "judge its server by"
                )

        # Task references
        self.result_processor_task: asyncio.Task[None] | None = None
        self.self_monitor_task: asyncio.Task[None] | None = None
        self.watchdog_task: asyncio.Task[None] | None = None
        self.heartbeat_task: asyncio.Task[None] | None = None

        # Collect system info once
        self.hostname: str = platform.node()
        self.ip_address: str | None = configured_address(config.get("ip_address"))

        # Get process handle for metrics
        self.process = psutil.Process()
        # Initialize CPU baseline (first call returns 0.0, subsequent calls are accurate)
        self.process.cpu_percent(interval=None)

        # Initialize modular components
        self._initialize_modules(cache_file)

    def _initialize_modules(self, cache_file: Path) -> None:
        """Initialize all agent module components."""
        # Registration module
        self.registration = AgentRegistration(
            config=self.config,
            credentials=self.credentials,
        )
        self.registration.hostname = self.hostname

        # Check manager
        self.check_manager = CheckManager(
            config=self.config,
            cache_file=cache_file,
            credentials=self.credentials,
            on_orphaned_agent=self._handle_orphaned_agent,
            admission=self.admission,
        )

        # Check executor
        self.check_executor = CheckExecutor(
            config=self.config,
            metrics=self.metrics,
            check_stats=self.check_manager.check_stats,
            semaphore=self.semaphore,
            result_queue=self.result_queue,
            last_state=self.last_state,
            run_id=self.run_id,
        )

        # The checks someone asks this agent to run now
        self.check_runs = CheckRuns(
            config=self.config,
            build=self.check_manager.build,
            executor=self.check_executor,
            admission=self.admission,
        )
        self.reporter.on_answer = self.check_runs.told

        # Result processor
        self.result_processor = ResultProcessor(
            config=self.config,
            reporter=self.reporter,
            result_queue=self.result_queue,
            result_queue_timeout=self.result_queue_timeout,
            result_processor_retry_delay=self.result_processor_retry_delay,
        )

        # Heartbeat sender
        self.heartbeat_sender = HeartbeatSender(
            config=self.config,
            metrics=self.metrics,
            reporter=self.reporter,
            job_processor=self.job_processor,
            credentials=self.credentials,
            process=self.process,
            on_config_reload=self._reload_checks,
            on_agent_approved=self._handle_agent_approved,
        )
        self.heartbeat_sender.on_recovery_secret_refused = (
            self._handle_recovery_secret_refused
        )
        self.heartbeat_sender.on_agent_unknown = self._handle_orphaned_agent
        self.heartbeat_sender.admission = self.admission
        self.admission.on_hold(self._drop_checks)
        self.admission.on_hold(self.job_processor.halt)
        self.admission.on_hold(self.check_runs.halt)
        self.heartbeat_sender.on_answer = self.check_runs.told
        self.heartbeat_sender.error_counts.watch()
        self.heartbeat_sender.run_id = self.run_id
        self.heartbeat_sender.hostname = self.hostname
        self.heartbeat_sender.ip_address = self.ip_address
        self.heartbeat_sender.checks = self.checks
        self.heartbeat_sender.result_queue = self.result_queue
        self.heartbeat_sender.check_executor = self.check_executor

        # Health monitor
        self.health_monitor = HealthMonitor(
            config=self.config,
            metrics=self.metrics,
            reporter=self.reporter,
            result_queue=self.result_queue,
            checks=self.checks,
            watchdog_interval=self.watchdog_interval,
            watchdog_stall_threshold=self.watchdog_stall_threshold,
            heartbeat_interval=self.heartbeat_interval,
        )
        self.heartbeat_sender.health_monitor = self.health_monitor
        if self.watch is not None:
            self.heartbeat_sender.watch = self.watch
            self.check_executor.on_result = self.watch.saw

        # Lifecycle manager
        self.lifecycle_manager = LifecycleManager(
            config=self.config,
            metrics=self.metrics,
            result_queue=self.result_queue,
            reporter=self.reporter,
            job_processor=self.job_processor,
            heartbeat_sender=self.heartbeat_sender,
            result_processor=self.result_processor,
            health_monitor=self.health_monitor,
            run_id=self.run_id,
            shutdown_timeout=self.shutdown_timeout,
        )

    # ========================================================================
    # Callback methods for module coordination
    # ========================================================================

    async def _handle_orphaned_agent(self) -> bool:
        """The server answered that it has no such agent (its 404 marked
        agent-unknown): register again, at most once per backoff interval
        (callback for check_manager and heartbeat_sender). Every HTTP client
        moves to the registration key a new registration leaves in config."""
        # The server's own word that it has no such agent: nothing of it
        # runs any more, registered again or not.
        self.admission.hold("the server has no such agent")
        before = self.config.get("auth_key")
        registered = await self.registration.register_again_when_forgotten()
        if self.config.get("auth_key") != before:
            await self._move_clients_to_auth_key()
        return registered

    async def _reload_checks(self) -> bool:
        """Reload checks from server (callback for heartbeat_sender); True
        when the server served them."""
        await self.load_checks()
        return self.check_manager.served

    async def _handle_agent_approved(self) -> bool:
        """Handle agent approval and key recovery (callback for heartbeat_sender)."""
        success = await self.registration.recover_agent_key()
        if success:
            await self._move_clients_to_auth_key()
        elif self.registration.secret_refused:
            # recover-key refused the secret as void (a revoke), though the
            # heartbeat did not (a server with authentication off lets the
            # heartbeat through): register again from here too.
            await self._handle_recovery_secret_refused()
        return success

    async def _handle_recovery_secret_refused(self) -> bool:
        """A heartbeat refused the recovery secret (a revoke): recover or,
        refused there too, register again (callback for heartbeat_sender).
        Every HTTP client moves to whatever key that left in config."""
        before = self.config.get("auth_key")
        registered = await self.registration.register_again_after_revoke()
        if self.config.get("auth_key") != before:
            await self._move_clients_to_auth_key()
        if registered:
            # A new pending agent: the revoked install's checks run no more.
            self.admission.hold("registered again as a new agent")
        return registered

    def _drop_checks(self) -> None:
        """Run no checks and keep none cached, at each hold (`Admission`):
        every check run in flight (waiting for a slot, between retries) is
        cancelled. The checks come back only from the server, once it admits
        the agent."""
        for task in list(self._check_tasks):
            task.cancel()
        self.checks = []
        self.heartbeat_sender.checks = self.checks
        self.health_monitor.checks = self.checks
        self.check_manager.drop_checks_cache()

    async def _move_clients_to_auth_key(self) -> None:
        """Rebuild the reporter's and job processor's clients on config's auth_key."""
        new_auth_key = self.config["auth_key"]

        # Reporter caches auth_key and bakes the Authorization header into
        # its httpx client at start(). Refresh both so subsequent reports
        # use the new agent-specific key instead of the registration token.
        if self.reporter:
            self.reporter.auth_key = new_auth_key
            if self.reporter.client:
                await self.reporter.client.aclose()
                self.reporter.client = traced(
                    httpx.AsyncClient(
                        timeout=30.0,
                        headers={
                            "User-Agent": "LuxSwirl-Agent/1.0",
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {new_auth_key}",
                        },
                    )
                )
                self.logger.info("Updated reporter client with agent-specific key")

        # Update job processor client with new key
        if self.job_processor and self.job_processor.client:
            await self.job_processor.client.aclose()
            job_timeout = self.config.get("job_timeout", 30.0)
            self.job_processor.client = traced(
                httpx.AsyncClient(
                    timeout=job_timeout,
                    headers={
                        "User-Agent": "LuxSwirl-Agent/1.0",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {new_auth_key}",
                    },
                )
            )
            self.logger.info("Updated job processor client with the agent's key")

    # ========================================================================
    # Public API methods (delegate to modules)
    # ========================================================================

    def register_check_type(self, name: str, check_class: type[BaseCheck]) -> None:
        """
        Register a check type with the agent.

        Args:
            name: The name of the check type
            check_class: The class implementing the check
        """
        self.check_manager.register_check_type(name, check_class)

    def register_job_type(self, job_class: type[BaseJob]) -> None:
        """
        Register a job handler type with the agent.

        Args:
            job_class: The class implementing the job handler
        """
        self.job_processor.register_job_type(job_class)
        self.logger.info(
            "Registered job type",
            extra={"job_type": job_class.job_type},
        )

    async def load_checks(self) -> None:
        """Load checks from server API (or fallback to cache/local config)."""
        self.checks = await self.check_manager.load_checks()
        # Update references in other modules
        self.heartbeat_sender.checks = self.checks
        self.heartbeat_sender.checks_loaded(
            served=self.check_manager.served, version=self.check_manager.served_version
        )
        self.health_monitor.checks = self.checks
        if self.watch is not None:
            self.watch.runs(self.checks)

    def _start_check(self, check: BaseCheck) -> None:
        """Run `check` in a task of its own. A check that cannot be started, or
        whose run fails outside its own result, is logged and leaves every other
        check and the run loop as they were. One whose last run has not started yet
        is not started again: with a limit too low for the checks, runs would pile
        up without end."""
        if self.check_executor.unstarted(check):
            limit = self.check_executor.max_concurrent_checks
            if self._too_low != limit:
                self._too_low = limit
                self.logger.warning(
                    "Checks wait longer than their interval for a slot: runs are "
                    "skipped. Raise max_concurrent_checks",
                    extra={"check_name": check.name, "max_concurrent_checks": limit},
                )
            return

        def finished(task: asyncio.Task[None]) -> None:
            self._check_tasks.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                self.logger.error(
                    "Check run failed without a result",
                    exc_info=error,
                    extra={"check_name": check.name},
                )

        # swallowed-exceptions: one check's fault is that check's, logged here; a
        # raise would end the loop that runs all of them.
        try:
            task = asyncio.create_task(self.run_check(check))
            self._check_tasks.add(task)
            task.add_done_callback(finished)
        except Exception:
            self.logger.exception("Check could not be started")

    async def run_check(self, check: BaseCheck) -> None:
        """
        Run a single check and collect the result.

        Args:
            check: The check to run
        """
        await self.check_executor.run_check(check)

    async def get_health(self) -> dict[str, Any]:
        """
        Get health information about the agent.

        Returns:
            Dictionary with health information
        """
        return await self.health_monitor.get_health()

    # ========================================================================
    # Main lifecycle methods
    # ========================================================================

    async def shutdown(self, signal: signals.Signals | None = None) -> None:
        """
        Shutdown the agent gracefully.

        Args:
            signal: Optional signal that triggered shutdown
        """
        self._stop_requested.set()
        # One stop, however many signals: a second beside the first would end the
        # process before the first has stored what it holds.
        if self._stopping is None or (self._stopping.done() and self.running):
            self._stopping = asyncio.create_task(self._shut_down(signal))
        await asyncio.shield(self._stopping)

    async def _shut_down(self, signal: signals.Signals | None) -> None:
        """The stop itself (`shutdown`)."""
        # Update task references for lifecycle manager
        self.lifecycle_manager.result_processor_task = self.result_processor_task
        self.lifecycle_manager.self_monitor_task = self.self_monitor_task
        self.lifecycle_manager.watchdog_task = self.watchdog_task
        self.lifecycle_manager.heartbeat_task = self.heartbeat_task
        self.lifecycle_manager.running = self.running

        if self.watch is not None:
            await self.watch.aclose()
        # First: what a run someone asked for reports is sent with the rest.
        await self.check_runs.stop()
        await self.lifecycle_manager.shutdown(signal)

        # Sync running state back
        self.running = self.lifecycle_manager.running

    async def run(self) -> bool:
        """Main run loop for the agent.

        Returns:
            False when the agent cannot continue (it could not register), True
            when it ran until it was stopped.
        """
        self.logger.info("Starting LuxSwirl Agent")

        # Register with server if we don't have credentials
        if not self.credentials.has_credentials():
            self.logger.info("No credentials found - registering with server")
            if await self.registration.register_with_server():
                self.logger.info(
                    "Registration successful",
                    extra={"agent_id": str(self.config.get("agent_id"))},
                )
            else:
                self.logger.error("Failed to register with server - cannot continue")
                return False

        elif not await self.registration.ensure_recoverable():
            self.logger.error("Failed to re-register with server - cannot continue")
            return False

        self.logger.info(
            "Agent ID",
            extra={"agent_id": str(self.config.get("agent_id"))},
        )

        # NOTE: signal handlers are installed ONCE, by app/main.py, before run() is
        # awaited. They must call LuxSwirlAgent.shutdown() — which drains via the
        # lifecycle manager AND syncs `running` back onto this object, so this loop
        # ends and the process exits. Registering a second set here used to override
        # main's with a handler that only cleared the LifecycleManager's own flag:
        # the agent drained correctly but `self.running` stayed True, run() spun
        # forever, and the container was SIGKILLed at the stop timeout.

        # Before the first word from the server: it may be away.
        if self.watch is not None:
            self.watch.start()

        # Load checks
        if not self._stop_requested.is_set():
            await self.load_checks()

        if self._stop_requested.is_set():
            # `shutdown` found nothing running to stop, so nothing starts.
            self.logger.info("Stopped while starting")
            if self.watch is not None:
                await self.watch.aclose()
            await aclose_all()
            return True

        if not self.checks:
            self.logger.warning("No checks loaded - agent will run in job-only mode")
        else:
            self.logger.info(
                "Loaded checks",
                extra={"check_count": len(self.checks)},
            )

        # Start the background tasks
        self.running = True

        # Start all module components
        self.result_processor.running = True
        self.heartbeat_sender.start()
        self.health_monitor.start()
        self.lifecycle_manager.running = True

        # Start result processor
        self.result_processor_task = asyncio.create_task(
            self.result_processor.process_results()
        )

        # Start watchdog task if enabled
        if self.watchdog_enabled:
            self.logger.info("Enabling watchdog monitor")
            self.watchdog_task = asyncio.create_task(
                self.health_monitor.monitor_result_processing()
            )

        # Start heartbeat sender
        if self.config.get("enable_heartbeat", True):
            self.logger.info("Enabling heartbeat sender")
            self.heartbeat_task = asyncio.create_task(
                self.heartbeat_sender.send_heartbeat()
            )

        # Start job processor
        await self.job_processor.start()
        self.logger.info("Job processor started")
        self.check_runs.start()

        try:
            # Log initial heartbeat
            self.logger.info(
                "Agent starting",
                extra={
                    "check_count": len(self.checks),
                    "max_concurrent_checks": self.max_concurrent_checks,
                    "batch_size": self.reporter.batch_size,
                },
            )

            # Main check loop
            while self.running:
                if self._stop_requested.is_set():
                    # `shutdown` drains what is running, then clears `running`:
                    # start nothing more, and leave it the loop.
                    await asyncio.sleep(_STOP_WAIT)
                    continue
                # None while the server holds the agent out.
                checks = [] if self.admission.held else self.checks
                for check in self.schedule.due(checks, time.monotonic()):
                    self._start_check(check)

                # Until the next check is due, a reload can have brought one
                # (`_LOOP_WAIT`), or a stop is asked for.
                wait = min(self.schedule.seconds_left(time.monotonic()), _LOOP_WAIT)
                # swallowed-exceptions: the timeout is the wait elapsing.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_requested.wait(), wait)

        except asyncio.CancelledError:
            self.logger.info("Agent task cancelled")
            await self.shutdown()
        except Exception:
            self.logger.exception("Error in main loop")
            await self.shutdown()
            raise
        finally:
            # Ensure clean shutdown
            if self.running:
                await self.shutdown()
        return True
