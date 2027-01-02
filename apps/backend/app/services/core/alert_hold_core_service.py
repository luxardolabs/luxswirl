"""
Alert holds - the outage a global alert does not tell of.

The upgrade that brings global alerts to every check holds back the checks
already down, slow or silent then (`AlertHold`), so it does not announce every
old outage at once. A hold covers that one outage and nothing after it: where
the stored results leave a doubt that it is still the same one, it ends, and
the alert tells of what it finds.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.latency_threshold import latency_breaches, threshold_for
from app.core.liveness import silent_after
from app.core.telemetry import spanned
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.models.agent_model import Agent
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AlertTriggerType, AssignmentMode
from app.schemas.check_outage_schema import CheckView
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService

# How long past its silence threshold a check may go without a result and still
# be in the same outage: the server and its agents restart during an upgrade.
_RESTART = timedelta(hours=1)


class AlertHoldCoreService:
    """Decides whether a held alert-check pair is still in the held outage."""

    @staticmethod
    @spanned()
    async def still_held(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        result: CheckResult,
        view: CheckView,
        held_since: datetime,
    ) -> bool:
        """Whether `result` belongs to the outage or breach the pair is held
        for. The hold follows that outage, its `held_since` moved to each result
        found to be part of it, and is deleted when it is over: the check up (or
        its latency on the safe side) across its agents, or a result that begins
        another outage."""
        config = threshold_for(alert.trigger_config, check.latency_warn_ms)
        by_latency = alert.trigger_type == AlertTriggerType.THRESHOLD
        if by_latency:
            if result.latency_ms is None:
                # A timeout says nothing of the latency.
                return True
            bad, over = latency_breaches(result.latency_ms, config), view.clear(config)
        else:
            bad, over = not result.success, view.up
        if not bad and not over:
            return True
        if bad and await AlertHoldCoreService._goes_on(
            db, check, result, held_since, config if by_latency else None
        ):
            await AlertCoverageCRUD.move_hold(db, alert.id, check.id, result.timestamp)
            return True
        await AlertCoverageCRUD.end_hold(db, alert.id, check.id)
        return False

    @staticmethod
    @spanned()
    async def _goes_on(
        db: AsyncSession,
        check: Check,
        result: CheckResult,
        held_since: datetime,
        threshold: dict[str, Any] | None,
    ) -> bool:
        """Whether this bad result goes on the outage the pair was in at
        `held_since` (a latency breach, with `threshold`).

        It does when its own agent was in it then, no good result has been
        stored since, and the agent has not been without results for so long
        that the outage may have ended unseen. For a check that runs on one
        agent at a time a good result of any agent ends it; the agents of a
        replicate check are each judged by their own.
        """
        agent_id = result.agent_id
        then = await AlertCRUD.latest_results_by_agent(
            db,
            check.id,
            [agent_id],
            at_or_before=held_since,
            with_latency=threshold is not None,
        )
        if not then or (
            not latency_breaches(then[0].latency_ms, threshold)
            if threshold is not None
            else then[0].success
        ):
            return False
        since = await AlertCoverageCRUD.results_between(
            db,
            check.id,
            held_since,
            result.timestamp,
            agent_id=(
                agent_id if check.assignment_mode == AssignmentMode.REPLICATE else None
            ),
        )
        if threshold is None:
            if since.any_success:
                return False
        # Every latency breaches when the lowest and the highest do.
        elif since.lowest_ms is not None and not (
            latency_breaches(since.lowest_ms, threshold)
            and latency_breaches(since.highest_ms, threshold)
        ):
            return False
        newest = await AlertCRUD.get_recent_results_for_check(
            db, check.id, 2, at_or_before=result.timestamp, agent_id=agent_id
        )
        previous = min(
            (row.timestamp for row in newest if row.timestamp < result.timestamp),
            default=result.timestamp,
        )
        return bool(
            result.timestamp - previous
            <= silent_after(check.interval_seconds) + _RESTART
        )

    @staticmethod
    @spanned()
    async def end_unwatched(
        db: AsyncSession, assigned: Sequence[tuple[Check, list[Agent], list[Agent]]]
    ) -> int:
        """End every hold whose pair the alert no longer watches; how many.

        The alert is disabled or deleted, or switched off for the check, or its
        filters leave the check out; or the check is disabled, or no active agent
        runs it. Nothing tells whether the held outage ended meanwhile, so once
        the alert covers the check again it tells of what it finds. `assigned` is
        every enabled check with the active agents that run it.
        """
        pairs = await AlertCoverageCRUD.all_holds(db)
        if not pairs:
            return 0
        running: dict[UUID, Check] = {
            check.id: check for check, agents, _ in assigned if agents
        }
        alerts = await AlertCoverageCRUD.enabled_global_alerts(
            db, {alert_id for alert_id, _ in pairs}
        )
        off = await AlertCoverageCRUD.switched_off_pairs(db, list(alerts))
        filters = {
            alert_id: AlertCoverageCoreService.filters(config)
            for alert_id, config in alerts.items()
        }
        ended = [
            (alert_id, check_id)
            for alert_id, check_id in pairs
            if alert_id not in filters
            or check_id not in running
            or (alert_id, check_id) in off
            or not AlertCoverageCoreService.matches(
                filters[alert_id], running[check_id]
            )
        ]
        await AlertCoverageCRUD.end_holds(db, ended)
        return len(ended)
