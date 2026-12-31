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
from collections.abc import Callable
from typing import Any

from uuid_extensions import uuid7

from app.agent.check_slots import CheckSlots
from app.agent.result_limits import sendable
from app.checks._lookups import LookupTimeoutError
from app.checks._process_limit import NoProcessError
from app.checks._secrets import given_secrets, off_the_loop, without_secrets
from app.checks.base import BaseCheck, CheckConfigError
from app.core.telemetry import record_exception_in_span, spanned
from app.core.tracing import finish_run, name_run
from app.shared.check_error import CheckFailureKind, result_error_fields
from app.shared.check_retry import retry_fits
from app.shared.logger import get_logger
from app.shared.secret_mask import SecretMask
from app.shared.ssrf import SsrfBlockedError

logger = get_logger("luxswirl.agent.check_executor")

# How long a run cut off (its timeout, or the server holding the agent out) may take
# to clean up. Past it the run is left behind, so no target holds a slot.
CLEANUP_SECONDS = 2.0


class StillRunningError(Exception):
    """The check's last run was cut off and has not ended."""


def _same(one: BaseCheck, other: BaseCheck) -> bool:
    """Whether both run the same check with the same script. A reload of the checks
    makes each anew; one whose script was corrected is another."""
    return str(one.check_id) == str(other.check_id) and one.config.get(
        "script_code"
    ) == other.config.get("script_code")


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
        # Told of each result a check's run ends with (set by the agent).
        self.on_result: Callable[[dict[str, Any]], None] | None = None
        # Each check's last configuration error, so it is logged once.
        self._config_errors: dict[str, str] = {}
        # The checks with a run that waits for its first slot.
        self._unstarted: set[str] = set()
        # Runs that outlived their cleanup, and whose they are, held until they end.
        self._left_behind: dict[asyncio.Task[dict[str, Any]], BaseCheck] = {}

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

    async def try_once(self, check: BaseCheck, slots: CheckSlots) -> dict[str, Any]:
        """The result of one attempt in one of `slots`, counted and reported nowhere:
        a check someone tries before it is saved, or a disabled one."""
        try:
            async with slots:
                timeout = _number(check, "timeout", 10)
                result, _ = await self._run(check, timeout, 0.0)
        finally:
            # Nobody runs it again: its configuration error is remembered for none.
            self._config_errors.pop(str(check.check_id), None)
        return result

    @spanned()
    async def run_check(
        self,
        check: BaseCheck,
        *,
        slots: CheckSlots | None = None,
        on_first: Callable[[dict[str, Any], bool], None] | None = None,
    ) -> None:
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
            slots: Where the first attempt takes its slot, for a run someone asked
                for; the checks' own by default, as every retry's is
            on_first: Told the first attempt's result, and whether it is tried again
        """
        name_run(check.check_id, check.name, check.config.get("check_type"))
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
        first_in = slots or self.semaphore
        # A run asked for has places of its own: it says nothing of a scheduled one
        # that still waits.
        if slots is None:
            self._unstarted.add(key)
        try:
            await first_in.acquire()
        finally:
            if slots is None:
                self._unstarted.discard(key)
        try:
            started_at = time.time()
            result, longest = await self._run(check, timeout, longest)
        finally:
            first_in.release()

        def tries_again() -> bool:
            return (
                not result["success"]
                and attempts <= retries
                and retry_fits(next_run - time.monotonic(), retry_interval, longest)
            )

        if on_first is not None:
            on_first(dict(result), tries_again())
        while tries_again():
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
            if not retry_fits(finish_by - time.monotonic(), 0, longest):
                return None, longest
            return await self._run(check, timeout, longest)

    @spanned(operation="attempt")
    async def _run(
        self, check: BaseCheck, timeout: float, longest: float
    ) -> tuple[dict[str, Any], float]:
        """Run the check once, in a slot the caller holds; a failure is a result.

        Returns the result and the longest attempt so far, this one included.
        """
        begun = time.monotonic()
        key = str(check.check_id)
        try:
            result = self._held_to_limit(check, await self._within(check, timeout))
            self._config_errors.pop(key, None)
        except CheckConfigError as e:
            record_exception_in_span(e)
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
        except TimeoutError as e:
            record_exception_in_span(e)
            why = check.why_cut_off()
            self.logger.warning(
                "Check timed out",
                extra={"check_name": check.name, "reason": why},
            )
            result = (
                self._failure(check, why, CheckFailureKind.AGENT_NO_PROCESS)
                if why
                else self._failure(check, "timeout", CheckFailureKind.TIMEOUT_ERROR)
            )
        except (NoProcessError, StillRunningError) as e:
            record_exception_in_span(e)
            self.logger.warning(
                "Check could not run",
                extra={"check_name": check.name, "reason": e},
            )
            result = self._failure(
                check,
                str(e),
                CheckFailureKind.AGENT_NO_PROCESS
                if isinstance(e, NoProcessError)
                else CheckFailureKind.UNKNOWN_ERROR,
            )
        except LookupTimeoutError as e:
            record_exception_in_span(e)
            # A slow resolver is the target's failure, like an unreachable host.
            self.logger.warning(
                "Check target lookup timed out",
                extra={"check_name": check.name, "reason": e},
            )
            result = self._failure(check, str(e), CheckFailureKind.NAME_UNRESOLVED)
        except SsrfBlockedError as e:
            record_exception_in_span(e)
            # The policy refusing the target is the check's result, not a fault:
            # the refusal itself is already logged, with the address and range.
            self.logger.warning(
                "Check target refused by the SSRF policy",
                extra={"check_name": check.name, "reason": e},
            )
            result = self._failure(check, str(e), CheckFailureKind.BLOCKED)
        except Exception as e:
            record_exception_in_span(e)
            self.logger.exception(
                "Check failed with exception",
                extra={"check_name": check.name},
            )
            result = self._failure(check, str(e), CheckFailureKind.UNKNOWN_ERROR)
        if mask := given_secrets(check.config).mask:
            # In a thread: a site can fill the console with more than a loop should wait
            # for, once for each secret.
            result = await off_the_loop(self._masked, result, mask)
        # A cancelled check's cleanup counts: this is how long an attempt
        # really holds the check.
        return result, max(longest, timeout, time.monotonic() - begun)

    @staticmethod
    def _masked(result: dict[str, Any], mask: SecretMask) -> dict[str, Any]:
        """`result` with no value of a secret, in the text it is sent as. A script can
        return what is no text yet (an exception, a page's bytes): masked as it stands,
        it would be written out, value and all, after the mask."""
        said = sendable({k: v for k, v in result.items() if k != "artifacts"})
        # No file is kept of such a run, one its script made included: a picture shows
        # what was typed, and no mask reads one.
        none: dict[str, Any] = {"artifacts": []} if "artifacts" in result else {}
        return without_secrets(said, mask) | none

    @staticmethod
    def _held_to_limit(check: BaseCheck, result: dict[str, Any]) -> dict[str, Any]:
        """`result`, failed when the check passed slower than its `latency_fail_ms`:
        a failure like any other, tried again as one, that keeps what it measured."""
        limit = _number(check, "latency_fail_ms", 0)
        latency = result.get("latency_ms")
        if not limit or not result["success"] or not isinstance(latency, int | float):
            return result
        if latency <= limit:
            return result
        return {
            **result,
            "success": False,
            "error": f"Answered in {latency:.1f} ms, over its limit of {limit:.0f} ms",
            **result_error_fields(CheckFailureKind.LATENCY_LIMIT),
        }

    async def _within(self, check: BaseCheck, timeout: float) -> dict[str, Any]:
        """The result of `check.run()`, whatever its target does: a run past
        `timeout` is cancelled and has `CLEANUP_SECONDS` to end.

        In a task of its own, so a check that loses its cancel, or answers it with
        a result, still ends as cancelled here.

        Raises:
            StillRunningError: Its last run was cut off and still goes on.
            TimeoutError: It did not finish in time.
        """
        await self._end_left_behind(check)
        run = asyncio.create_task(check.run())
        try:
            await asyncio.wait({run}, timeout=timeout)
            if run.done():
                return run.result()
        finally:
            if not run.done():
                await self._cut_off(check, run)
        raise TimeoutError

    async def _end_left_behind(self, check: BaseCheck) -> None:
        """Cut off again what an earlier cut left of `check`'s runs. One that takes
        every cancel for an error of its own (a script's bare `except:`) keeps what
        it holds, a browser for one, so no other is started beside it.

        Raises:
            StillRunningError: One still goes on.
        """
        left = {run for run, whose in self._left_behind.items() if _same(whose, check)}
        if not left:
            return
        for run in left:
            run.cancel()
        _, going_on = await asyncio.wait(left, timeout=CLEANUP_SECONDS)
        if going_on:
            raise StillRunningError(
                "The check's last run was cut off at its timeout and still goes on, "
                "so it was not run again: a script must not catch the cancel (a bare "
                "`except:` does; `except Exception:` does not)"
            )

    async def _cut_off(
        self, check: BaseCheck, run: asyncio.Task[dict[str, Any]]
    ) -> None:
        """Cancel `run` and wait out its cleanup, at most `CLEANUP_SECONDS`."""

        def ended(task: asyncio.Task[dict[str, Any]]) -> None:
            self._left_behind.pop(task, None)
            # Read, or asyncio logs it as an error nobody looked at.
            if not task.cancelled():
                task.exception()

        self._left_behind[run] = check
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
        # A check run because someone asked can be one this agent has not loaded yet.
        stats = self.check_stats.setdefault(
            check.name,
            {"total_runs": 0, "successes": 0, "failures": 0, "total_latency": 0},
        )
        self.metrics["checks_executed"] += 1
        if result["success"]:
            self.metrics["checks_succeeded"] += 1
            stats["successes"] += 1
        else:
            self.metrics["checks_failed"] += 1
            stats["failures"] += 1

        stats["total_runs"] += 1
        if result.get("latency_ms"):
            stats["total_latency"] += result["latency_ms"]

        agent_id = self.config.get("agent_id", "unknown")
        result["result_id"] = result_id  # UUID for artifact linking
        result["agent_id"] = str(agent_id) if agent_id != "unknown" else "unknown"
        result["agent_run_id"] = self.run_id
        result["timestamp"] = started_at

        finish_run(result, result["agent_id"])

        self.last_state[check.name] = result
        if self.on_result is not None:
            self.on_result(result)
        await self.result_queue.put(result)

        if self.result_queue.qsize() > self.metrics["result_queue_max_size"]:
            self.metrics["result_queue_max_size"] = self.result_queue.qsize()
