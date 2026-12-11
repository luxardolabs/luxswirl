"""
Whether the server lets this agent run checks and jobs.

One gate for everything the agent runs. The server's word decides it: a
heartbeat answered with `approval_status` "active", or checks it serves,
admit the agent; any other answer from the server itself holds it out:

- a heartbeat answered 200 with another status (paused, disabled, archived,
  rejected, pending);
- any refusal the server marked (a 401 or 403 carrying `X-LuxSwirl-Refused`,
  on a heartbeat, a checks fetch or a job's start notice);
- its 404 marked `agent-unknown` (deleted, or its database reset).

A hold stops everything at once: the checks are dropped and their cache
deleted, queued jobs are discarded and running ones cancelled (each holder
registers its part with `on_hold`). Nothing runs again until the server
admits the agent. An answer the server did not give (the network down, a 5xx,
a proxy's unmarked error) changes nothing: an admitted agent keeps running, and
one that has not heard from the server since it started runs its check cache.
"""

from collections.abc import Callable

from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.admission")


class Admission:
    """The server's latest word on whether this agent may run anything."""

    def __init__(self) -> None:
        # None: no answer from the server since start; True: admitted;
        # False: held out.
        self._admitted: bool | None = None
        self._on_hold: list[Callable[[], None]] = []

    @property
    def held(self) -> bool:
        """Whether the server's latest answer holds the agent out."""
        return self._admitted is False

    def on_hold(self, stop: Callable[[], None]) -> None:
        """Call `stop` at every hold."""
        self._on_hold.append(stop)

    def admit(self) -> bool:
        """The server admits the agent; True when it was not admitted before."""
        was = self._admitted
        self._admitted = True
        if was is False:
            logger.info("The server admits this agent again: running its checks")
        return was is not True

    def hold(self, why: str) -> None:
        """The server holds the agent out: stop everything it runs."""
        if self._admitted is not False:
            logger.warning(
                "The server holds this agent out: running no checks or jobs",
                extra={"reason": why},
            )
        self._admitted = False
        for stop in self._on_hold:
            stop()
