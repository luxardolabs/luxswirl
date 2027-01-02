"""
Runs a check because someone asked, and answers its result.

The server says that a run waits in its answer to a report or a heartbeat, and the
agent then takes it. It goes on asking for `ASK_FOR_SECONDS` after the last one, each
time in a request the server holds open until a run comes: a person trying a check
tries it again, and that one starts at once. While nobody asks, nothing is sent.

The runs have places of their own (`PLACES`), so an agent at its concurrency limit
still answers, and no more are taken than there are places for. A check that is not
saved, or is disabled, is run once and reported nowhere else. Any other runs as its
schedule would run it: its first attempt is answered, then it is retried and reported.
"""

import asyncio
import contextlib
import time
from collections.abc import Callable
from typing import Any

import httpx

from app.agent import server_api
from app.agent.admission import Admission
from app.agent.check_executor import CheckExecutor
from app.agent.check_slots import CheckSlots
from app.agent.http_client import is_servers_error, server_client, server_refused
from app.agent.result_limits import fit_result, json_body
from app.checks._ssrf_policy import apply_server_policy
from app.checks.base import BaseCheck
from app.core.telemetry import create_client_span
from app.shared.agent_protocol import response_data
from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.check_runs")

# The runs in hand at once.
PLACES = 2
# How long the agent goes on asking once it has run one.
ASK_FOR_SECONDS = 300.0
# How long the server holds an ask open.
HOLD_SECONDS = 20
# The least time from one ask answered with nothing to the next: the server answers at
# once, not after `HOLD_SECONDS`, while it holds too many of this agent's asks open.
ASK_EVERY_SECONDS = 2.0
# The waits between the attempts at an answer the server does not take: it gives a run
# up a minute past the check's timeout.
RETRY_DELAYS: tuple[float, ...] = (1, 2, 5, 10, 20)


class CheckRuns:
    """Takes the runs asked of this agent, runs them, and answers them."""

    def __init__(
        self,
        config: dict[str, Any],
        build: Callable[[dict[str, Any]], BaseCheck | None],
        executor: CheckExecutor,
        admission: Admission,
    ) -> None:
        """
        Args:
            config: The agent's configuration (its id and key are read at each use)
            build: Makes the check a run describes
            executor: Runs it
            admission: Whether the server lets the agent run anything
        """
        self.config = config
        self.build = build
        self.executor = executor
        self.admission = admission
        self._slots = CheckSlots(PLACES)
        self._waiting = asyncio.Event()
        self._place_freed = asyncio.Event()
        # The runs that hold a place, by id.
        self._in_hand: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._loop_task = asyncio.create_task(self._ask_when_told())

    async def stop(self) -> None:
        """End what runs: nobody is answered, and the server gives those runs up."""
        ending = [task for task in (self._loop_task, *self._tasks) if task is not None]
        for task in ending:
            task.cancel()
        if ending:
            await asyncio.wait(ending, timeout=1.0)

    def halt(self) -> None:
        """The server holds the agent out: run nothing more. It fails them itself."""
        self._waiting.clear()
        for task in list(self._tasks):
            task.cancel()

    def told(self, answer: dict[str, Any]) -> None:
        """Read the server's answer to a report or a heartbeat."""
        if answer.get("check_runs_waiting") is True and not self.admission.held:
            self._waiting.set()

    async def _ask_when_told(self) -> None:
        while True:
            await self._waiting.wait()
            self._waiting.clear()
            try:
                await self._ask_for_a_while()
            # swallowed-exceptions: the next answer that says one waits asks again.
            except Exception:
                logger.exception("Could not take the check runs asked for")

    async def _ask_for_a_while(self) -> None:
        """Take runs until none has come for `ASK_FOR_SECONDS`, or the server does
        not answer: its next answer to a report or a heartbeat says if one waits."""
        until = time.monotonic() + ASK_FOR_SECONDS
        while time.monotonic() < until and not self.admission.held:
            free = PLACES - len(self._in_hand)
            if free <= 0:
                self._place_freed.clear()
                await self._place_freed.wait()
                continue
            asked = time.monotonic()
            orders = await self._take(free)
            if orders is None:
                return
            if not orders:
                await asyncio.sleep(asked + ASK_EVERY_SECONDS - time.monotonic())
            for order in orders:
                self._begin(order)
            if orders:
                until = time.monotonic() + ASK_FOR_SECONDS

    async def _take(self, limit: int) -> list[dict[str, Any]] | None:
        """The runs the server hands over, or None when it did not answer."""
        headers = self._headers()
        try:
            with create_client_span("CheckRuns", "post_claim"):
                response = await server_client().post(
                    server_api.check_runs_url(self.config),
                    params={
                        "agent_id": str(self.config.get("agent_id")),
                        "limit": limit,
                        "wait": HOLD_SECONDS,
                    },
                    headers=headers,
                    timeout=HOLD_SECONDS + 10.0,
                )
        except httpx.HTTPError as e:
            logger.warning(
                "Could not ask for check runs", extra={"error_type": type(e).__name__}
            )
            return None
        if server_refused(response) and headers != self._headers():
            # The key was replaced while the server held the ask open: its refusal is
            # of the old one.
            return None
        if server_refused(response):
            self.admission.hold(f"its ask for runs is refused {response.status_code}")
            return None
        try:
            answer = response_data(response.json()) if response.is_success else {}
        except ValueError:
            answer = {}
        runs = answer.get("runs")
        if not isinstance(runs, list):
            logger.warning(
                "The server did not answer an ask for check runs",
                extra={"status_code": response.status_code},
            )
            return None
        apply_server_policy(answer)
        return [run for run in runs if isinstance(run, dict)]

    def _begin(self, order: dict[str, Any]) -> None:
        if self.admission.held:
            return
        run_id = str(order.get("run_id"))
        self._in_hand.add(run_id)
        run = asyncio.create_task(self._run(run_id, order))
        # Freed however it ends, cancelled before its first step included.
        run.add_done_callback(lambda _: self._free(run_id))
        self._keep(run)

    def _keep(self, task: asyncio.Task[None]) -> None:
        def ended(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if not done.cancelled() and (error := done.exception()) is not None:
                logger.error("A check run failed without a result", exc_info=error)

        self._tasks.add(task)
        task.add_done_callback(ended)

    def _free(self, run_id: str) -> None:
        self._in_hand.discard(run_id)
        self._place_freed.set()

    async def _run(self, run_id: str, order: dict[str, Any]) -> None:
        """Run the check, and answer for it."""
        check = self.build(order.get("check") or {})
        if check is None:
            logger.warning(
                "A check run names no check that can run", extra={"run_id": run_id}
            )
            return
        if not order.get("report"):
            result = await self.executor.try_once(check, self._slots)
            self._free(run_id)
            await self._answer(run_id, result, will_retry=False)
            return

        def first(result: dict[str, Any], will_retry: bool) -> None:
            # Answered beside the run: its retries keep their time, in the checks'
            # slots, and this place is another run's.
            self._free(run_id)
            self._keep(
                asyncio.create_task(self._answer(run_id, result, will_retry=will_retry))
            )

        await self.executor.run_check(check, slots=self._slots, on_first=first)

    async def _answer(
        self, run_id: str, result: dict[str, Any], *, will_retry: bool
    ) -> None:
        """Send a run's result, again while the server does not answer."""
        # A screenshot or a trace belongs to a stored result.
        fitted = fit_result({k: v for k, v in result.items() if k != "artifacts"})
        fitted["timestamp"] = time.time()
        body = json_body({"result": fitted, "will_retry": will_retry})
        for delay in (*RETRY_DELAYS, None):
            with contextlib.suppress(httpx.HTTPError):
                with create_client_span("CheckRuns", "post_result"):
                    response = await server_client().post(
                        server_api.check_run_result_url(self.config, run_id),
                        content=body,
                        headers={**self._headers(), "Content-Type": "application/json"},
                        timeout=10.0,
                    )
                if response.is_success:
                    return
                if server_refused(response) or (
                    response.status_code < 500
                    and response.status_code not in (401, 403, 408, 429)
                    and is_servers_error(response)
                ):
                    break
            if delay is not None:
                await asyncio.sleep(delay)
        logger.error(
            "A check run's result is lost: the server did not take it",
            extra={"run_id": run_id},
        )

    def _headers(self) -> dict[str, str]:
        key = self.config.get("auth_key")
        return {"Authorization": f"Bearer {key}"} if key else {}
