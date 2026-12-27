"""A check as its status and threshold alerts see it at one result."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.latency_threshold import latency_breaches, threshold_value
from app.models.check_model import Check
from app.models.check_result_model import CheckResult


@dataclass(frozen=True)
class CutOff:
    """A span of a check's results its agent could not send when they were due,
    as the alerts of the first result decided after them read it."""

    since: datetime
    until: datetime
    # Whose results they are, on a check several agents each run; None for a check
    # one agent at a time speaks for.
    agent_id: UUID | None


@dataclass(frozen=True)
class DownAncestor:
    """A check that is down and mutes one that depends on it, at any distance."""

    check: Check
    # What the muted check itself depends on: `check`, or the way to it.
    through: Check

    def told(self) -> str:
        """What is down, as the muted notification's log row says it."""
        name = self.check.display_name
        if self.check.id == self.through.id:
            return f"parent check '{name}' is down"
        return (
            f"'{name}', which it depends on through "
            f"'{self.through.display_name}', is down"
        )


@dataclass(frozen=True)
class CheckView:
    """A check as its alerts see it at one result: each running agent's latest
    result (`results`) and latest result with a latency (`latencies`)."""

    results: Sequence[CheckResult]
    latencies: Sequence[CheckResult]
    # An agent that runs it has results that wait to be decided: nothing says yet that
    # the check is up, or its latency clear, there.
    waiting: bool = False
    # The agents a maintenance window covers, of a check others run too: a failure of
    # theirs is held, so it neither starts an outage nor lets one be called over.
    away: frozenset[UUID] = frozenset()

    @staticmethod
    def of(result: CheckResult) -> CheckView:
        """The view of a check one result speaks for alone."""
        return CheckView(
            results=[result],
            latencies=[result] if result.latency_ms is not None else [],
        )

    @property
    def down(self) -> bool:
        """Whether any running agent's latest result fails."""
        return any(not result.success for result in self.speaking)

    @property
    def speaking(self) -> list[CheckResult]:
        """The latest results but the failures a maintenance window holds."""
        return [
            result
            for result in self.results
            if result.success or result.agent_id not in self.away
        ]

    @property
    def up(self) -> bool:
        """Whether every running agent's latest result succeeds."""
        return (
            bool(self.results)
            and all(result.success for result in self.results)
            and not self.waiting
        )

    def breached(self, config: dict[str, Any] | None) -> bool:
        """Whether any running agent's latest latency meets the threshold."""
        return any(
            latency_breaches(result.latency_ms, config)
            for result in self.latencies
            if result.agent_id not in self.away
        )

    def held_back(
        self, config: dict[str, Any] | None, *, by_latency: bool
    ) -> UUID | None:
        """The agent whose failure (or latency, `by_latency`) a maintenance window
        holds, when it alone keeps the check from being up (or clear)."""
        if self.waiting or (self.breached(config) if by_latency else self.down):
            return None
        bad = (
            result.agent_id
            for result in (self.latencies if by_latency else self.results)
            if result.agent_id in self.away
            and (
                latency_breaches(result.latency_ms, config)
                if by_latency
                else not result.success
            )
        )
        return next(bad, None)

    def worst(self, config: dict[str, Any] | None) -> CheckResult | None:
        """The latest result whose latency breaches the threshold most, or
        None while none does: what a breach notification tells of."""
        breaching = [
            result
            for result in self.latencies
            if latency_breaches(result.latency_ms, config)
            and result.agent_id not in self.away
        ]
        operator = (config or {}).get("operator", ">")
        if not breaching:
            return None
        if operator in ("<", "<="):
            return min(breaching, key=lambda r: float(r.latency_ms or 0))
        return max(breaching, key=lambda r: float(r.latency_ms or 0))

    def newest_clear(self, config: dict[str, Any] | None) -> CheckResult | None:
        """The newest latest result whose latency is on the safe side: what a
        latency recovery tells of."""
        safe = [
            result
            for result in self.latencies
            if not latency_breaches(result.latency_ms, config)
        ]
        return max(safe, key=lambda r: r.timestamp) if safe else None

    def clear(self, config: dict[str, Any] | None) -> bool:
        """Whether every running agent's latest latency is on the safe side."""
        return (
            threshold_value(config) is not None
            and bool(self.latencies)
            and not self.waiting
            and not any(
                latency_breaches(result.latency_ms, config)
                for result in self.latencies
            )
        )
