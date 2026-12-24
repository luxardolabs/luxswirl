"""
Agent check execution management.

Handles the execution of individual checks including:
- Concurrency control (`CheckSlots`)
- Timeout handling, per attempt
- Retries of a failing check, reported as one run
- Metrics tracking (success/failure rates)
- Result queue management
"""

import asyncio
import time
from typing import Any

from uuid_extensions import uuid7

from app.agent.check_slots import CheckSlots
from app.checks._lookups import LookupTimeoutError
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.check_error import CheckFailureKind, result_error_fields
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

logger = get_logger("luxswirl.agent.check_executor")

# How long a run cut off (its timeout, or the server holding the agent out) may take
# to clean up. Past it the run is left behind, so no target holds a slot.
CLEANUP_SECONDS = 2.0


def _number(check: BaseCheck, setting: str, default: float) -> float:
    """The check's `setting` above zero, or `default` when it holds no such number:
    a setting that cannot be read never keeps the check from its result."""
    value = check.config.get(setting)
    return value if isinstance(value, int | float) and value > 0 else default


class CheckExecutor:
    """Manages execution of individual checks with concurrency control."""

    def __init__(
        self,
        config: dict[str, Any],
        metrics: dict[str, Any],
        check_stats: dict[str, Any],
        semaphore: CheckSlots,
        result_queue: asyncio.Queue[dict[str, Any]],
        last_state: dict[str, Any],
        run_id: str,
    ):
        """
        Initialize check executor.

        Args:
            config: Agent configuration
            metrics: Agent metrics dict
            check_stats: Check statistics dict
            semaphore: The slots checks run in
            result_queue: Queue for results
            last_state: Dict tracking last check states
            run_id: Unique run ID for this agent instance
        """
        self.config = config
        self.metrics = metrics
        self.check_stats = check_stats
        self.semaphore = semaphore
        self.result_queue = result_queue
        self.last_state = last_state
        self.run_id = run_id
        self.logger = logger
        # Each check's last configuration error, so it is logged once.
        self._config_errors: dict[str, str] = {}
        # The checks with a run that waits for its first slot.
        self._unstarted: set[str] = set()
        # Runs that outlived their cleanup, held until they end.
        self._left_behind: set[asyncio.Task[dict[str, Any]]] = set()

    @property
    def max_concurrent_checks(self) -> int:
        """The most checks that run at once. The server can change it: a check
        already running keeps the slot it holds, and those that wait or start from
        then on are held to the new limit."""
        return self.semaphore.limit

    @max_concurrent_checks.setter
    def max_concurrent_checks(self, most: int) -> None:
        self.semaphore.limit = most

    def unstarted(self, check: BaseCheck) -> bool:
        """Whether a run of `check` still waits for its first slot: another one
        would only wait behind it."""
        return str(check.check_id) in self._unstarted

    async def run_check(self, check: BaseCheck) -> None:
        """
        Run a check, retrying a failure, and report the run once.

        A failed attempt is tried again up to `retry_attempts` times,
        `retry_interval` seconds apart, while the next attempt can still finish
        before the check's next scheduled run (`interval`): an attempt is expected
        to last its timeout, or as long as the longest one so far (a cancelled
        check's cleanup counts), and that is checked again once it has a slot.
        `timeout` applies to each attempt. The run reports its last attempt's
        result once, stamped with the time the run got its slot, with the number of
        attempts in `metrics.attempts`: a check that recovers on a retry is one
        success. The wait between attempts holds no concurrency slot.

        Args:
            check: The check to run
        """
        timeout = _number(check, "timeout", 10)
        retries = int(_number(check, "retry_attempts", 0))
        retry_interval = _number(check, "retry_interval", 30)
        next_run = time.monotonic() + _number(check, "interval", 60)
        self.logger.debug(
            "Running check",
            extra={"check_name": check.name},
        )

        # Generate unique result ID before execution (for artifact linking)
        # Use UUIDv7 (time-ordered) for better database performance with time-series data
        result_id = uuid7()

        attempts = 1
        longest = 0.0
        key = str(check.check_id)
        self._unstarted.add(key)
        try:
            await self.semaphore.acquire()
        finally:
            self._unstarted.discard(key)
        try:
            started_at = time.time()
            result, longest = await self._run(check, timeout, longest)
        finally:
            self.semaphore.release()
        while not result["success"] and attempts <= retries:
            if time.monotonic() + retry_interval + longest > next_run:
                break
            await asyncio.sleep(retry_interval)
            retried, longest = await self._attempt(check, timeout, longest, next_run)
            if retried is None:  # its slot came too late to finish before next_run
                break
            result = retried
            attempts += 1

        metrics = result.get("metrics")
        result["metrics"] = {
            **(metrics if isinstance(metrics, dict) else {}),
            "attempts": attempts,
        }
        await self._record(check, result, str(result_id), started_at)

    async def _attempt(
        self,
        check: BaseCheck,
        timeout: float,
        longest: float,
        finish_by: float,
    ) -> tuple[dict[str, Any] | None, float]:
        """One retry of the check inside a concurrency slot.

        Returns the result (None when, once in its slot, an attempt expected to
        last `longest` could not finish by `finish_by`) and the longest attempt so
        far, this one included.
        """
        async with self.semaphore:
            if time.monotonic() + longest > finish_by:
                return None, longest
            return await self._run(check, timeout, longest)

    async def _run(
        self, check: BaseCheck, timeout: float, longest: float
    ) -> tuple[dict[str, Any], float]:
        """Run the check once, in a slot the caller holds; a failure is a result.

        Returns the result and the longest attempt so far, this one included.
        """
        begun = time.monotonic()
        key = str(check.check_id)
        try:
            result = await self._within(check, timeout)
            self._config_errors.pop(key, None)
        except CheckConfigError as e:
            # The same every interval until the check is edited: logged when
            # it first appears or changes, and every run is its failed result.
            if self._config_errors.get(key) != str(e):
                self._config_errors[key] = str(e)
                self.logger.warning(
                    "Check configuration invalid",
                    extra={"check_name": check.name, "error": e},
                )
            result = self._failure(
                check, f"Invalid configuration: {e}", CheckFailureKind.INVALID_CONFIG
            )
        except TimeoutError:
            self.logger.warning(
                "Check timed out",
                extra={"check_name": check.name},
            )
            result = self._failure(check, "timeout", CheckFailureKind.TIMEOUT_ERROR)
        except LookupTimeoutError as e:
            # A slow resolver is the target's failure, like an unreachable host.
            self.logger.warning(
                "Check target lookup timed out",
                extra={"check_name": check.name, "reason": e},
            )
            result = self._failure(check, str(e), CheckFailureKind.NAME_UNRESOLVED)
        except SsrfBlockedError as e:
            # The policy refusing the target is the check's result, not a fault:
            # the refusal itself is already logged, with the address and range.
            self.logger.warning(
                "Check target refused by the SSRF policy",
                extra={"check_name": check.name, "reason": e},
            )
            result = self._failure(check, str(e), CheckFailureKind.BLOCKED)
        except Exception as e:
            self.logger.exception(
                "Check failed with exception",
                extra={"check_name": check.name},
            )
            result = self._failure(check, str(e), CheckFailureKind.UNKNOWN_ERROR)
        # A cancelled check's cleanup counts: this is how long an attempt
        # really holds the check.
        return result, max(longest, timeout, time.monotonic() - begun)

    async def _within(self, check: BaseCheck, timeout: float) -> dict[str, Any]:
        """The result of `check.run()`, whatever its target does: a run past
        `timeout` is cancelled and has `CLEANUP_SECONDS` to end.

        In a task of its own, so a check that loses its cancel, or answers it with
        a result, still ends as cancelled here.

        Raises:
            TimeoutError: It did not finish in time.
        """
        run = asyncio.create_task(check.run())
        try:
            await asyncio.wait({run}, timeout=timeout)
            if run.done():
                return run.result()
        finally:
            if not run.done():
                await self._cut_off(check, run)
        raise TimeoutError

    async def _cut_off(
        self, check: BaseCheck, run: asyncio.Task[dict[str, Any]]
    ) -> None:
        """Cancel `run` and wait out its cleanup, at most `CLEANUP_SECONDS`."""

        def ended(task: asyncio.Task[dict[str, Any]]) -> None:
            self._left_behind.discard(task)
            # Read, or asyncio logs it as an error nobody looked at.
            if not task.cancelled():
                task.exception()

        self._left_behind.add(run)
        run.add_done_callback(ended)
        run.cancel()
        try:
            await asyncio.wait({run}, timeout=CLEANUP_SECONDS)
        finally:
            if not run.done():
                self.logger.warning(
                    "Check did not end when it was cut off: left behind, its slot freed",
                    extra={"check_name": check.name},
                )
                # Ends a cleanup that waits on the target.
                run.cancel()

    @staticmethod
    def _failure(
        check: BaseCheck, error: str, error_type: CheckFailureKind
    ) -> dict[str, Any]:
        return {
            "check_id": str(check.check_id),
            "display_name": check.name,
            "check_type": check.config["check_type"],
            "target": check.config["target"],
            "success": False,
            "latency_ms": None,
            "error": error,
            **result_error_fields(error_type),
        }

    async def _record(
        self,
        check: BaseCheck,
        result: dict[str, Any],
        result_id: str,
        started_at: float,
    ) -> None:
        """Count the run, stamp the agent's metadata, and queue it for reporting."""
        self.metrics["checks_executed"] += 1
        if result["success"]:
            self.metrics["checks_succeeded"] += 1
            self.check_stats[check.name]["successes"] += 1
        else:
            self.metrics["checks_failed"] += 1
            self.check_stats[check.name]["failures"] += 1

        self.check_stats[check.name]["total_runs"] += 1
        if result.get("latency_ms"):
            self.check_stats[check.name]["total_latency"] += result["latency_ms"]

        agent_id = self.config.get("agent_id", "unknown")
        result["result_id"] = result_id  # UUID for artifact linking
        result["agent_id"] = str(agent_id) if agent_id != "unknown" else "unknown"
        result["agent_run_id"] = self.run_id
        result["timestamp"] = started_at

        self.last_state[check.name] = result
        await self.result_queue.put(result)

        if self.result_queue.qsize() > self.metrics["result_queue_max_size"]:
            self.metrics["result_queue_max_size"] = self.result_queue.qsize()
