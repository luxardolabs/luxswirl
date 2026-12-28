"""
Synthetic Check Module - Implements Playwright-based synthetic monitoring.

This check type executes user-provided Python scripts using Playwright
for browser automation. It captures screenshots, traces, and browser metrics.
"""

import asyncio
import contextlib
import copy
import inspect
import re
import time
import traceback
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Page

from app.agent.result_limits import sendable
from app.checks._browser_driver import async_playwright
from app.checks._process_limit import refusals, why_not_started
from app.checks._secrets import given_secrets, off_the_loop
from app.checks._user_agent import browser_user_agent
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.check_error import CheckFailureKind
from app.shared.logger import get_logger
from app.shared.script_params import ScriptParams, parameters_taken

logger = get_logger("luxswirl.agent.checks.synthetic")

# How long a browser may take to close. Its driver ends it after that.
_CLOSE_SECONDS = 1.0
# Playwright's own words for a page or a browser that lost a process, in the first line
# of a script's failure.
_LOST_A_PROCESS = re.compile(
    r"^Script execution failed: (?:Error|TargetClosedError): .*"
    r"(?:(?:Page|Target) crashed|Target page, context or browser has been closed)"
)
_NOT_STARTED = "Playwright initialization failed: "


def _status_refusal(status: object) -> str | None:
    """Why a script's result with this `status` does not say how its run went; None for
    one that does. A run never passes for want of a word. The status is not quoted: it
    is the script's own text."""
    if status is None:
        return (
            "run_check() must return a dictionary with a status: add "
            "'status': 'success' or 'status': 'failure' to every return"
        )
    if status not in ("success", "failure"):
        return (
            "run_check() must return a dictionary with a status of 'success' or "
            "'failure', and this one is neither"
        )
    return None


def _listed(errors: object) -> list[object]:
    """What a script gave as its `errors`, as a list. A text is one error: taken apart
    into its letters, a secret in it would pass every mask. So is a mapping."""
    if errors is None:
        return []
    one = isinstance(errors, str | bytes | Mapping | BaseException)
    return [errors] if one or not isinstance(errors, Iterable) else [*errors]


def _described(error: BaseException) -> str:
    """`error` as `<its class>: <its text>` (`TimeoutError: Page.goto: ...`):
    its text alone names no class (`str(ValueError("x"))` is `x`)."""
    return f"{type(error).__name__}: {error}"


class SyntheticCheck(BaseCheck):
    """Synthetic monitoring check using Playwright browser automation."""

    # How often the container had been refused a process when the browser that starts
    # now began to; None once it runs.
    _starting_from: int | None = None

    def why_cut_off(self) -> str | None:
        """A driver or a browser with no process left for it can hang in its start."""
        if self._starting_from is None:
            return None
        why = why_not_started(None, self._starting_from)
        return why and f"{_NOT_STARTED}{why}"

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate synthetic check configuration.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing or invalid
        """
        super().validate_config(config)

        # Synthetic checks require script_code
        if "script_code" not in config or not config["script_code"]:
            raise CheckConfigError(
                f"Synthetic check {config.get('name', 'unknown')} must have 'script_code'"
            )

    async def run(self) -> dict[str, Any]:
        """Execute the synthetic check.

        Returns:
            A dictionary containing the check result with artifacts
        """
        cfg = self.config
        script_code = cfg["script_code"]
        params = self._params()
        # A screenshot or a trace shows what the script typed, and is read by more
        # people than may read a secret: a run given one keeps neither.
        captures = not params.secrets
        timeout = cfg.get("timeout", 30)  # Default 30s for synthetic checks
        headless = cfg.get("headless", True)

        result_data: dict[str, Any] = {
            "status": "unknown",
            "steps": [],
            "errors": [],
            "console_errors": [],
            "request_failures": [],
            "browser_timing": {},
            "artifacts": [],  # Will contain screenshot and trace data
            # The class of the exception that failed the run (`TimeoutError`,
            # `ValueError`), or None: the server shows a reader who is not shown
            # the script this name alone, never the error's text.
            "error_type": None,
        }

        start_time = self.start_timer()
        refused_before = self._starting_from = refusals()
        # Why the browser had no process for the run, when that is what failed it.
        no_process: str | None = None

        try:
            async with async_playwright() as p:
                # Launch browser (use defaults like in standalone synthetic)
                browser = await p.chromium.launch(headless=headless)
                context = await browser.new_context(
                    user_agent=await browser_user_agent(browser)
                )
                page = await context.new_page()
                self._starting_from = None

                # Capture console errors
                page.on(
                    "console",
                    lambda msg: (
                        result_data["console_errors"].append(msg.text)
                        if msg.type == "error"
                        else None
                    ),
                )

                # Capture request failures
                page.on(
                    "requestfailed",
                    lambda req: result_data["request_failures"].append(
                        {"url": req.url, "failure": req.failure}
                    ),
                )

                try:
                    try:
                        # Start tracing with screenshots and snapshots
                        if captures:
                            await context.tracing.start(
                                screenshots=True, snapshots=True
                            )

                        # Execute the user's script with timeout (time only the script, not Playwright overhead)
                        script_start = self.start_timer()
                        check_result, failed_as = await asyncio.wait_for(
                            self._execute_user_script(
                                script_code, page, cfg["target"], params
                            ),
                            timeout=timeout,
                        )
                        script_execution_time_ms = self.stop_timer(script_start)

                        # Extract results from user script
                        result_data["status"] = check_result.get("status")
                        if refusal := _status_refusal(result_data["status"]):
                            result_data["status"] = "failure"
                            result_data["errors"].append(refusal)
                        result_data["steps"] = check_result.get("steps", [])
                        result_data["errors"].extend(
                            _listed(check_result.get("errors"))
                        )
                        result_data["script_execution_time_ms"] = (
                            script_execution_time_ms
                        )

                        # Add any custom fields from user script
                        for key, value in check_result.items():
                            if key not in ["status", "steps", "errors"]:
                                result_data[key] = value
                        # Set after the script's own fields, so a script cannot name it.
                        result_data["error_type"] = failed_as
                        if failed_as and _LOST_A_PROCESS.search(
                            str(next(iter(result_data["errors"]), ""))
                        ):
                            no_process = why_not_started(None, refused_before)

                    except TimeoutError:
                        result_data["status"] = "failure"
                        result_data["errors"].append(
                            f"Script execution timed out after {timeout}s"
                        )
                        result_data["error_type"] = TimeoutError.__name__
                    # swallowed-exceptions: a failing script is the check's result; its error and traceback are returned in result_data["errors"]
                    except Exception as e:
                        result_data["status"] = "failure"
                        result_data["errors"].append(
                            f"Script execution failed: {_described(e)}"
                        )
                        result_data["errors"].append(traceback.format_exc())
                        result_data["error_type"] = type(e).__name__

                    # Capture browser timing metrics
                    try:
                        result_data["browser_timing"] = await page.evaluate(
                            "() => JSON.parse(JSON.stringify(window.performance.timing))"
                        )
                    # swallowed-exceptions: timing is optional enrichment on top of
                    # the check result; a closed or crashed page loses it, which
                    # is not a check failure.
                    except Exception as timing_error:
                        logger.debug(
                            "Could not read browser timing after synthetic run",
                            extra={"error": timing_error},
                        )

                    if captures:
                        await self._capture(page, context, result_data)

                finally:
                    # Alone here: a run cut off (its timeout, a held agent) has
                    # nobody to read a screenshot or a trace, and ends at once.
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(_CLOSE_SECONDS):
                            await browser.close()

        # swallowed-exceptions: the failure is the check's result, sent to the
        # server; its traceback goes to DEBUG so a browser that will not start
        # cannot flood the log every interval.
        except Exception as e:
            logger.debug(
                "Synthetic check failed outside its script",
                exc_info=True,
                extra={"check_name": self.name},
            )
            result_data["status"] = "failure"
            result_data["error_type"] = type(e).__name__
            no_process = why_not_started(e, refused_before)
            if not no_process:
                result_data["errors"].append(f"{_NOT_STARTED}{_described(e)}")
                result_data["errors"].append(traceback.format_exc())
        # Masked before they are made one text, which would quote a secret in them again,
        # in a form no mask looks for.
        result_data["errors"] = sendable(result_data["errors"])
        if mask := given_secrets(cfg).mask:
            result_data["errors"] = await off_the_loop(
                mask.value, result_data["errors"]
            )
        if no_process:
            # A script's own error stays beside it, without its traceback.
            result_data["errors"] = [
                f"{_NOT_STARTED}{no_process}",
                *map(str, result_data["errors"][:1]),
            ]

        # Calculate total execution time (Playwright overhead + page load)
        total_execution_time = self.stop_timer(start_time)

        # Determine success based on status
        success = result_data["status"] == "success"

        # The first three errors, whatever a script listed as one.
        error_message = None
        if not success and result_data["errors"]:
            error_message = "; ".join(map(str, result_data["errors"][:3]))

        # Extract artifacts for separate upload (remove from result_data for metrics)
        artifacts = result_data.pop("artifacts", [])

        # For synthetic checks, use script execution time as primary metric
        # This measures the actual test duration (first page to last page)
        # Excludes Playwright overhead (browser launch, screenshot, trace, shutdown)
        script_execution_ms = result_data.get("script_execution_time_ms")

        # Capture browser timing for reference (first page load only)
        browser_latency_ms = None
        browser_timing = result_data.get("browser_timing")
        if browser_timing and isinstance(browser_timing, dict):
            try:
                load_end = browser_timing.get("loadEventEnd")
                nav_start = browser_timing.get("navigationStart")
                if load_end and nav_start:
                    browser_latency_ms = load_end - nav_start
            except TypeError:
                # window.performance.timing came back with non-numeric values.
                logger.debug(
                    "Non-numeric browser timing — latency not derived",
                    extra={"browser_timing": browser_timing},
                )

        # Primary metric: script execution time (what users care about)
        latency_ms = (
            script_execution_ms if script_execution_ms else total_execution_time
        )

        # Store all timing metrics for reference in UI
        result_data["total_execution_time_ms"] = total_execution_time
        result_data["browser_load_time_ms"] = browser_latency_ms

        # Return standardized result
        return self.create_result(
            success=success,
            latency_ms=latency_ms,
            error=error_message,
            error_type=CheckFailureKind.AGENT_NO_PROCESS if no_process else None,
            synthetic_status=result_data["status"],
            steps=result_data["steps"],
            console_errors=result_data["console_errors"],
            request_failures=result_data["request_failures"],
            browser_timing=result_data["browser_timing"],
            artifacts=artifacts,  # Binary artifacts for upload (top-level only)
            metrics={"synthetic": result_data},  # result_data no longer has artifacts
        )

    def _params(self) -> ScriptParams:
        """The check's parameters, and the secrets it names for its script.

        Raises:
            CheckConfigError: A secret was not given, with the reason.
        """
        secrets = given_secrets(self.config)
        named = self.config.get("script_secrets") or []
        return ScriptParams(
            # A copy: what a script writes into it is gone at its next run.
            copy.deepcopy(self.config.get("script_params") or {}),
            {str(name): secrets.get(str(name)).value or "" for name in named},
        )

    async def _capture(
        self, page: Page, context: BrowserContext, result_data: dict[str, Any]
    ) -> None:
        """Add a screenshot and the trace of the run to its artifacts."""
        # Capture screenshot
        try:
            screenshot_bytes = await page.screenshot(type="png", full_page=True)
            result_data["artifacts"].append(
                {
                    "type": "screenshot",
                    "content_type": "image/png",
                    "filename": f"{self.name}_screenshot.png",
                    "data": screenshot_bytes,
                    "size_bytes": len(screenshot_bytes),
                }
            )
        # swallowed-exceptions: the capture failure is recorded in the
        # check result's errors, sent to the server.
        except Exception as e:
            logger.debug(
                "Could not capture a screenshot after synthetic run",
                extra={"error": e},
            )
            result_data["errors"].append(f"Failed to capture screenshot: {str(e)}")

        # Capture trace
        trace_path = Path(f"/tmp/trace_{self.check_id}_{int(time.time())}.zip")
        try:
            try:
                # Stop tracing and get bytes
                await context.tracing.stop(path=trace_path)

                # to_thread, not a bare read: a Playwright trace zip is
                # routinely several MB, and this agent runs up to
                # max_concurrent_checks checks on one event loop — a
                # synchronous read here stalls every other check for the
                # length of the read.
                trace_bytes = await asyncio.to_thread(trace_path.read_bytes)
            finally:
                # Off-thread like the read above. Whatever ended the
                # capture: a run cut off here would leave its file.
                await asyncio.to_thread(trace_path.unlink, missing_ok=True)

            result_data["artifacts"].append(
                {
                    "type": "trace",
                    "content_type": "application/zip",
                    "filename": f"{self.name}_trace.zip",
                    "data": trace_bytes,
                    "size_bytes": len(trace_bytes),
                }
            )
        # swallowed-exceptions: the capture failure is recorded in the
        # check result's errors, sent to the server.
        except Exception as e:
            logger.debug(
                "Could not capture a trace after synthetic run",
                extra={"error": e},
            )
            result_data["errors"].append(f"Failed to capture trace: {str(e)}")

    async def _execute_user_script(
        self, script_code: str, page: Page, target: str, params: ScriptParams
    ) -> tuple[dict[str, Any], str | None]:
        """Execute user-provided script code in a controlled environment.

        Args:
            script_code: Python code to execute
            page: Playwright Page object
            target: The check's target
            params: The check's parameters, its secrets among them

        Returns:
            The check results from the user script, and the class name of the
            exception that failed it (None when none did)

        The user script must define an async function called `run_check` that takes
        `page`, a Playwright Page object, and may take `target` and `params` after it,
        and returns a dict with:
            - status: "success" or "failure"; the run fails without one
            - steps: List of step descriptions (optional)
            - errors: List of error messages (optional); they fail nothing by themselves
            - Any other custom fields
        """
        # Create a restricted globals dict for user script (matching standalone synthetic)
        script_globals = {
            "__builtins__": __builtins__,
            "page": page,
            "time": time,
            # Add safe modules user might need
            "re": __import__("re"),
        }

        # Execute the user script to define run_check function
        try:
            exec(script_code, script_globals)
        # swallowed-exceptions: the failure IS the check result, returned as a failed run with the traceback
        except Exception as e:
            return {
                "status": "failure",
                "steps": [],
                "errors": [
                    f"Script compilation failed: {_described(e)}",
                    traceback.format_exc(),
                ],
            }, type(e).__name__

        # Check if run_check function exists
        if "run_check" not in script_globals:
            return {
                "status": "failure",
                "steps": [],
                "errors": [
                    "Script must define an async function called 'run_check(page, target, params)'"
                ],
            }, None

        # Execute the run_check function
        try:
            run_check_func = script_globals["run_check"]
            # Written for `page` alone, a script is given that alone.
            named = [
                each.name
                for each in inspect.signature(run_check_func).parameters.values()
                if each.kind in (each.POSITIONAL_ONLY, each.POSITIONAL_OR_KEYWORD)
            ]
            given = (page, target, params)[: parameters_taken(named) or 1]
            result = await run_check_func(*given)

            # Validate result structure
            if not isinstance(result, dict):
                return {
                    "status": "failure",
                    "steps": [],
                    "errors": ["run_check() must return a dictionary"],
                }, None

            return result, None

        # swallowed-exceptions: the failure IS the check result, returned as a failed run with the traceback
        except Exception as e:
            return {
                "status": "failure",
                "steps": [],
                "errors": [
                    f"Script execution failed: {_described(e)}",
                    traceback.format_exc(),
                ],
            }, type(e).__name__
