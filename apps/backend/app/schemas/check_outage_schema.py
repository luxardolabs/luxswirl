"""A check as its status and threshold alerts see it at one result."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.latency_threshold import latency_breaches, threshold_for, threshold_value
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckFailureKind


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
    # It is up again, though it was not yet for what it mutes.
    is_back: bool = False
    # What it mutes is a call that never came, for which it was down as that was due.
    of_missed_call: bool = False

    def told(self) -> str:
        """What is down, as the muted notification's log row says it."""
        name = self.check.display_name
        state = (
            "was down when the call was due"
            if self.of_missed_call
            else "has only just come back"
            if self.is_back
            else "is down"
        )
        if self.check.id == self.through.id:
            return f"parent check '{name}' {state}"
        return (
            f"'{name}', which it depends on through "
            f"'{self.through.display_name}', {state}"
        )


def failed_for_latency(result: CheckResult) -> bool:
    """Whether a run failed because it was slower than its check's `latency_fail_ms`."""
    return not result.success and result.error_kind == CheckFailureKind.LATENCY_LIMIT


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
    # The check's own limit, for an alert set to it (`threshold_for`).
    latency_warn_ms: int | None = None
    # The agents not silent now, which that alert goes by, as the pages do; None when
    # one agent speaks for the check.
    heard: frozenset[UUID] | None = None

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

    def _heard(
        self, results: Sequence[CheckResult], config: dict[str, Any]
    ) -> Sequence[CheckResult]:
        """Of `results`, those an alert with this comparison goes by."""
        if self.heard is None or not config.get("passed_only"):
            return results
        return [result for result in results if result.agent_id in self.heard]

    def _latencies_for(self, config: dict[str, Any]) -> Sequence[CheckResult]:
        return self._heard(self.latencies, config)

    def _down_for(self, config: dict[str, Any], *, held_too: bool = True) -> bool:
        """Whether the check is down, for an alert that says nothing while it is; by
        the failures a maintenance window holds, too, unless not `held_too`."""
        return bool(config.get("passed_only")) and any(
            not result.success and (held_too or result.agent_id not in self.away)
            for result in self._heard(self.results, config)
        )

    def breached(self, config: dict[str, Any] | None) -> bool:
        """Whether any running agent's latest latency meets the threshold; with each
        check's own limit, only while the check is up."""
        config = threshold_for(config, self.latency_warn_ms)
        if self._down_for(config, held_too=False):
            return False
        return any(
            latency_breaches(result.latency_ms, config)
            and result.agent_id not in self.away
            for result in self._latencies_for(config)
        )

    def held_back(
        self, config: dict[str, Any] | None, *, by_latency: bool
    ) -> UUID | None:
        """The agent whose failure (or latency, `by_latency`) a maintenance window
        holds, when it alone keeps the check from being up (or clear)."""
        if self.waiting or (self.breached(config) if by_latency else self.down):
            return None
        config = threshold_for(config, self.latency_warn_ms) if by_latency else {}
        bad = [
            result.agent_id
            for result in (self._latencies_for(config) if by_latency else self.results)
            if (
                latency_breaches(result.latency_ms, config)
                if by_latency
                else not result.success
            )
        ]
        if config.get("passed_only"):
            bad += [
                result.agent_id
                for result in self._heard(self.results, config)
                if not result.success
            ]
        return next((agent_id for agent_id in bad if agent_id in self.away), None)

    def worst(self, config: dict[str, Any] | None) -> CheckResult | None:
        """The latest result whose latency breaches the threshold most, or
        None while none does: what a breach notification tells of."""
        config = threshold_for(config, self.latency_warn_ms)
        breaching = [
            result
            for result in self._latencies_for(config)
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
        config = threshold_for(config, self.latency_warn_ms)
        safe = [
            result
            for result in self._latencies_for(config)
            if not latency_breaches(result.latency_ms, config)
        ]
        return max(safe, key=lambda r: r.timestamp) if safe else None

    def clear(self, config: dict[str, Any] | None) -> bool:
        """Whether every running agent's latest latency is on the safe side."""
        config = threshold_for(config, self.latency_warn_ms)
        return (
            threshold_value(config) is not None
            and not self._down_for(config)
            and bool(self._latencies_for(config))
            and not self.waiting
            and not any(
                latency_breaches(result.latency_ms, config)
                for result in self._latencies_for(config)
            )
        )
