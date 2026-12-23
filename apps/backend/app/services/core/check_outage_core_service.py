"""Whether a check is in an outage, as its alerts judge it.

A check is down while any agent that currently runs it has a failing latest
result, and up once every such agent's latest result succeeds. A latency
threshold is breached while any such agent's latest latency meets it, and clear
once every one is on the safe side; a result with no latency (a timeout) is
passed over, so it neither starts nor ends a breach.

Each running agent's latest result counts however old it is: an agent that
stopped reporting keeps the check as it last saw it (the silence alerts tell of
the silence). A check one agent runs is judged by that agent's results.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock_lead import RESULT_CLOCK_TOLERANCE
from app.core.latency_threshold import COMPARISONS, threshold_value
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.schemas.check_outage_schema import CheckView
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService


class CheckOutageCoreService:
    """Reads a check's state across the agents that run it."""

    @staticmethod
    async def _agents(
        db: AsyncSession, check: Check, result: CheckResult
    ) -> list[UUID]:
        """The agents that run the check now, and `result`'s own."""
        running = await AgentAssignmentCoreService.agents_running(db, check)
        return list(dict.fromkeys([*running, result.agent_id]))

    @staticmethod
    async def ended_unwatched(
        db: AsyncSession,
        alert_id: UUID,
        check: Check,
        result: CheckResult,
        told_at: datetime,
        told_of: datetime,
        *,
        threshold: dict[str, Any] | None = None,
    ) -> bool:
        """Whether the outage the alert told of (at `told_at`, for the result of
        `told_of`) ended while the alert was not watching the check, so that
        `result` belongs to a later one; with `threshold`, its latency breach.

        The alert records the end of every outage it sees end, so only one that
        stopped covering the check since can have missed it: then the results
        stored until it covered the check again are read.
        """
        changed_at = await AlertCoverageCRUD.coverage_changed_at(db, alert_id, check.id)
        if changed_at is None or changed_at < told_at:
            return False
        comparison: tuple[str, float] | None = None
        if threshold is not None:
            value = threshold_value(threshold)
            operator = threshold.get("operator", ">")
            if value is None or operator not in COMPARISONS:
                return False
            comparison = (operator, value)
        return await AlertCoverageCRUD.was_fine_between(
            db,
            check.id,
            await CheckOutageCoreService._agents(db, check, result),
            told_of,
            # An agent's clock may lead the server's by the tolerance.
            min(result.timestamp, changed_at + RESULT_CLOCK_TOLERANCE),
            threshold=comparison,
        )

    @staticmethod
    async def view(db: AsyncSession, check: Check, result: CheckResult) -> CheckView:
        """The check at `result`: the latest results, up to it, of the agents
        that run the check now, and of `result`'s own agent (a late batch from
        an agent the check has since moved off still speaks for itself)."""
        agents = await CheckOutageCoreService._agents(db, check, result)
        if agents == [result.agent_id]:
            # One agent: its own newest latency may predate this result.
            latencies = (
                [result]
                if result.latency_ms is not None
                else await AlertCRUD.latest_results_by_agent(
                    db,
                    check.id,
                    agents,
                    at_or_before=result.timestamp,
                    with_latency=True,
                )
            )
            return CheckView(results=[result], latencies=latencies)
        results = await AlertCRUD.latest_results_by_agent(
            db, check.id, agents, at_or_before=result.timestamp
        )
        latencies = await AlertCRUD.latest_results_by_agent(
            db, check.id, agents, at_or_before=result.timestamp, with_latency=True
        )
        return CheckView(results=results or [result], latencies=latencies)
