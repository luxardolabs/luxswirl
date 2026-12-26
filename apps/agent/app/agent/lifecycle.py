"""
Agent lifecycle management.

Handles agent startup and shutdown including:
- Graceful shutdown coordination
- Final metrics reporting
- Task cleanup
- Signal handler registration
"""

from __future__ import annotations

import asyncio
import signal as signals
import time
from typing import TYPE_CHECKING, Any

from app.agent.http_client import aclose_all
from app.checks import _answer_process
from app.shared.logger import get_logger

if TYPE_CHECKING:
    from app.agent.health import HealthMonitor
    from app.agent.heartbeat import HeartbeatSender
    from app.agent.job_processor import JobProcessor
    from app.agent.reporter import Reporter
    from app.agent.result_processor import ResultProcessor

logger = get_logger("luxswirl.agent.lifecycle")

# How far into a stop results may still be sent: past it they are only stored, so
# they are on disk before Docker ends the process (10 s).
SEND_WITHIN_SECONDS = 8.0


class LifecycleManager:
    """Manages agent lifecycle: draining tasks and shutting down cleanly.

    Signal handling is NOT here — app/main.py owns it, so there is exactly one
    handler and it calls LuxSwirlAgent.shutdown() (which syncs the run-loop flag).
    """

    def __init__(
        self,
        config: dict[str, Any],
        metrics: dict[str, Any],
        result_queue: asyncio.Queue[dict[str, Any]],
        reporter: Reporter,
        job_processor: JobProcessor,
        heartbeat_sender: HeartbeatSender,
        result_processor: ResultProcessor,
        health_monitor: HealthMonitor,
        run_id: str,
        shutdown_timeout: float = 5.0,
    ) -> None:
        """
        Initialize lifecycle manager.

        Args:
            config: Agent configuration
            metrics: Agent metrics dict
            result_queue: Result queue for final processing
            reporter: Reporter instance
            job_processor: JobProcessor instance
            heartbeat_sender: HeartbeatSender instance for shutdown heartbeat
            result_processor: ResultProcessor whose loop shutdown stops
            health_monitor: HealthMonitor whose loops shutdown stops
            run_id: Unique run ID for this agent instance
            shutdown_timeout: Max seconds to wait for tasks during shutdown
        """
        self.config = config
        self.metrics = metrics
        self.result_queue = result_queue
        self.reporter = reporter
        self.job_processor = job_processor
        self.heartbeat_sender = heartbeat_sender
        self.result_processor = result_processor
        self.health_monitor = health_monitor
        self.run_id = run_id
        self.shutdown_timeout = shutdown_timeout
        self.logger = logger

        # Control flag (set by parent)
        self.running = False

        # Task references (set by parent)
        self.result_processor_task: asyncio.Task[None] | None = None
        self.self_monitor_task: asyncio.Task[None] | None = None
        self.watchdog_task: asyncio.Task[None] | None = None
        self.heartbeat_task: asyncio.Task[None] | None = None

    async def shutdown(self, signal: signals.Signals | None = None) -> None:
        """
        Shutdown the agent gracefully.

        Args:
            signal: Optional signal that triggered shutdown
        """
        if signal:
            self.logger.info(
                "Received exit signal",
                extra={"signal_name": signal.name},
            )

        if not self.running:
            # Already shutting down
            return

        self.logger.info("Shutting down...")
        self.running = False
        self.reporter.stop_by = time.monotonic() + SEND_WITHIN_SECONDS

        # Stop every loop first. Otherwise none of them ever exits: the wait
        # below runs out its whole timeout, and the regular heartbeat can still
        # report "online" after the shutdown heartbeat said "offline". The
        # result processor stops before the final drain below, so the two never
        # pull from the queue at once.
        self.heartbeat_sender.stop()
        self.result_processor.stop()
        self.health_monitor.stop()

        try:
            # Send final shutdown heartbeat to server
            await self.heartbeat_sender.send_shutdown_heartbeat(self.run_id)

            # Wait for tasks to complete with timeout
            wait_tasks: list[asyncio.Task[None]] = []

            if self.result_processor_task and not self.result_processor_task.done():
                wait_tasks.append(self.result_processor_task)

            if self.self_monitor_task and not self.self_monitor_task.done():
                wait_tasks.append(self.self_monitor_task)

            if self.watchdog_task and not self.watchdog_task.done():
                wait_tasks.append(self.watchdog_task)

            if self.heartbeat_task and not self.heartbeat_task.done():
                wait_tasks.append(self.heartbeat_task)

            if wait_tasks:
                try:
                    # Wait for up to shutdown_timeout seconds for tasks to complete
                    await asyncio.wait_for(
                        asyncio.gather(*wait_tasks, return_exceptions=True),
                        timeout=self.shutdown_timeout,
                    )
                except TimeoutError:
                    self.logger.warning(
                        "Timed out waiting for tasks to complete",
                        extra={"shutdown_timeout_seconds": self.shutdown_timeout},
                    )

            # Process any remaining results
            while not self.result_queue.empty():
                try:
                    results = []
                    # Get up to 50 results
                    for _ in range(min(50, self.result_queue.qsize())):
                        if not self.result_queue.empty():
                            results.append(await self.result_queue.get())

                    if results:
                        self.logger.info(
                            "Reporting final batch",
                            extra={"result_count": len(results)},
                        )
                        for result in results:
                            await self.reporter.add_result(result)
                # swallowed-exceptions: shutdown drain — a failure here must still let the remaining stop steps run
                except Exception:
                    self.logger.exception("Error processing final results")
                    break

            # Stop the reporter (after processing final results)
            await self.reporter.stop()

            # What the stop said is on disk may have changed since; what is there is
            # safe, so this has the time that sending had.
            await self.heartbeat_sender.correct_shutdown_heartbeat(
                self.run_id, self.reporter.stop_by - time.monotonic()
            )

            # Stop the job processor
            await self.job_processor.stop()

            # Close the process-lifetime HTTP clients (server + check-target pools)
            await aclose_all()

            # End the processes kept for reading answers
            await _answer_process.aclose_all()

        # swallowed-exceptions: shutdown drain — a failure here must still let the remaining stop steps run
        except Exception:
            self.logger.exception("Error during shutdown")

        self.logger.info("Shutdown complete")

    def start(self) -> None:
        """Start lifecycle management."""
        self.running = True

    def stop(self) -> None:
        """Stop lifecycle management (triggers shutdown)."""
        self.running = False
