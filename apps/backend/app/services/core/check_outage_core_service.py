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

from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.latency_threshold import latency_breaches
from app.core.liveness import silent_after
from app.crud.agent_crud import AgentCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.check_dependency_crud import CheckDependencyCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode
from app.schemas.check_outage_schema import CheckView, DownAncestor
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService


class CheckOutageCoreService:
    """Reads a check's state across the agents that run it."""

    @staticmethod
    async def view(
        db: AsyncSession,
        check: Check,
        result: CheckResult,
        decided: Mapping[UUID, datetime] | None = None,
        waiting: Collection[UUID] = (),
        away: frozenset[UUID] = frozenset(),
        *,
        own_limit: bool = False,
    ) -> CheckView:
        """The check at `result`: the latest results, up to it, of the agents
        that run the check now, and of `result`'s own agent (a late batch from
        an agent the check has since moved off still speaks for itself).

        A sibling's results are decided in its own order, so some stamped after
        `result` can be known already: `decided` is how far each agent's are,
        and its latest result is read up to there.
        An agent in `waiting` has results that wait to be decided: how the check is
        there is not known, so it speaks for nothing, and the check is neither up
        nor clear meanwhile. One in `away` is covered by a maintenance window.
        `own_limit`: an alert that goes by the check's own limit reads it, even when the
        check has none any more."""
        agents = list(
            dict.fromkeys(
                [
                    *await AgentAssignmentCoreService.agents_running(db, check),
                    result.agent_id,
                ]
            )
        )
        unknown = {who for who in agents if who in waiting} - {result.agent_id}
        agents = [who for who in agents if who not in unknown]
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
            return CheckView(
                [result],
                latencies,
                waiting=bool(unknown),
                away=away,
                latency_warn_ms=check.latency_warn_ms,
            )
        results = await AlertCRUD.latest_results_by_agent(
            db,
            check.id,
            agents,
            at_or_before=result.timestamp,
            decided=decided,
        )
        latencies = await AlertCRUD.latest_results_by_agent(
            db,
            check.id,
            agents,
            at_or_before=result.timestamp,
            decided=decided,
            with_latency=True,
        )
        view = CheckView(
            results or [result],
            latencies,
            waiting=bool(unknown),
            away=away,
            latency_warn_ms=check.latency_warn_ms,
        )
        if check.latency_warn_ms is None and not own_limit:
            return view
        # A covered agent that fails is heard, too: the end waits for it.
        everyone = replace(view, away=frozenset())
        heard = await CheckOutageCoreService.reporting(db, check, result, everyone)
        return replace(view, heard=frozenset(each.agent_id for each in heard))

    @staticmethod
    async def first_up_between(
        db: AsyncSession,
        check: Check,
        since: datetime,
        before: datetime,
        threshold: Mapping[str, Any] | None,
        *,
        heard_only: bool = False,
    ) -> CheckResult | None:
        """The result by which the check was up, from `since` and before `before`: the
        first moment every agent that runs it had last passed (with a latency
        `threshold`, had last been on its safe side; by a check's own limit, or
        `heard_only`, every agent not silent by then). For a check one agent at a time speaks for, the
        first such result of any agent. None when it never was."""
        own_limit = threshold is not None and bool(threshold.get("passed_only"))
        silent = silent_after(check.interval_seconds)
        shared = check.assignment_mode == AssignmentMode.REPLICATE
        running = (
            await AgentAssignmentCoreService.agents_running(db, check)
            if shared
            else None
        )

        def good(passed: bool, latency_ms: float | None) -> bool | None:
            if threshold is None:
                return passed
            if own_limit and not passed:
                return False  # down, which is no end of a slowness
            # A timeout says nothing of the latency.
            if latency_ms is None:
                return None
            return not latency_breaches(latency_ms, dict(threshold))

        known: dict[UUID, tuple[bool, datetime]] = {}
        if running is not None:
            for result in await AlertCRUD.latest_results_by_agent(
                db,
                check.id,
                running,
                at_or_before=since - timedelta(microseconds=1),
                with_latency=threshold is not None and not own_limit,
            ):
                was_good = good(result.success, result.latency_ms)
                if was_good is not None:
                    known[result.agent_id] = was_good, result.timestamp
        for who, at, passed, latency_ms in await AlertCRUD.runs_between(
            db, check.id, since, before, running
        ):
            now_good = good(passed, latency_ms)
            if now_good is None:
                continue
            if running is None:
                known = {}
            known[who] = now_good, at
            if (
                all(
                    each or ((own_limit or heard_only) and last < at - silent)
                    for each, last in known.values()
                )
                and now_good
            ):
                found = await CheckResultCRUD.list_for_check_at(db, check.id, [at])
                return found[0] if found else None
        return None

    @staticmethod
    async def reporting(
        db: AsyncSession, check: Check, judged: CheckResult, view: CheckView
    ) -> list[CheckResult]:
        """Of the view's latest results, those of the agents that were reporting as
        `judged` was measured: none older than the check's silence threshold
        before it, each read by the server's clock, as the check's shown health
        is (`current_result()`). A result stamped ahead was measured now at the
        latest."""
        latest = view.speaking
        if len(latest) == 1:
            return latest
        lags = await AgentCRUD.get_clock_lags(
            db, {judged.agent_id, *(result.agent_id for result in latest)}
        )

        def measured(result: CheckResult) -> datetime:
            return result.timestamp + lags.get(result.agent_id, timedelta())

        since = min(measured(judged), utc_now()) - silent_after(check.interval_seconds)
        return [result for result in latest if measured(result) >= since]

    @staticmethod
    async def down_above(
        db: AsyncSession, check: Check, result: CheckResult
    ) -> DownAncestor | None:
        """The check that mutes `check` as its `result` was measured: of those it
        depends on, at any distance, the furthest up that is down, the likeliest
        cause; None when none is.

        One is down when it is enabled and its health, read as it is shown
        (`current_result()`), is down. A result older than its silence threshold
        before `result` says nothing of now: a check that stopped being run (or has
        not run since) mutes nobody, nor does a disabled one, and neither hides one
        above it. A result stamped ahead by a fast clock was measured now at the
        latest. At most six statements, however long the chain.
        """
        if check.depends_on_check_id is None:
            return None
        above = await CheckDependencyCRUD.ancestors(db, check.id)
        ids = [each.id for each in above]
        behind = timedelta(seconds=result.agent.clock_behind_seconds or 0)
        current = await CheckResultCRUD.get_current_results_batch(
            db,
            ids,
            placement=await AgentAssignmentCoreService.placement(db, ids),
            at=min(result.timestamp + behind, utc_now()),
        )
        down = [
            each
            for each in above
            if each.id in current and not current[each.id].success
        ]
        return DownAncestor(down[-1], through=above[0]) if down else None
