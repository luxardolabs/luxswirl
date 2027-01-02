"""
Alert decisions - when each stored result's alerts are decided.

A report only stores its results and queues the key of each one an enabled
alert evaluates (`queue_report_results`), in its own transaction: it takes no
decision lock, reads no decision, writes no notification, so the agent is
answered as soon as its results are stored. The alert decision worker
(`app/background/alert_decision_worker.py`) then drives `decide_check` for
each check with queued results, one short transaction per check: its results
are decided oldest first (`AlertEvaluationCoreService.evaluate_check_result`),
each notification decided is written as a `pending` row of
`notification_logs`, and the check's cursor moves to the newest result taken of
an agent that runs it, all committed together. The delivery worker sends the rows.

An agent that was cut off sends what it stored beside its live results, in either
order. While it says that more is to follow (`agent_backlogs`), its results wait
(`_sort_agent_results`), and are then decided together. Its late results of a check are
history once a newer one is stored: they are never decided, so an outage that began and
ended meanwhile sends nothing. The first result decided after them is judged with them
behind it: the end of an outage told before the cut is told, and one still going on is.
"""

import zlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock_lead import RESULT_CLOCK_TOLERANCE
from app.core.datetime_utils import utc_now
from app.core.liveness import GRACE_SECONDS
from app.core.maintenance_schedule import MAX_ONCE
from app.core.telemetry import record_exception_in_span, spanned
from app.core.tracing import exporting, following, taken_over
from app.crud.alert_crud import AlertCRUD
from app.crud.alert_decision_crud import AgentResult, AlertDecisionCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode
from app.models.maintenance_window_model import MaintenanceHold
from app.schemas.check_outage_schema import CutOff
from app.schemas.check_result_schema import ReportDelivery
from app.schemas.maintenance_cover_schema import Cover
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert_decision")

# How often an agent reports when it has no interval of its own.
_REPORT_INTERVAL_SECONDS = 10
# How long a backlog is waited for in all: past it an outage going on now is told, though
# the results before it are not all here.
_LONGEST_WAIT = timedelta(minutes=15)
# How far back a result's own window is looked for: an agent may stamp one in any year.
_LONGEST_WINDOW = MAX_ONCE + timedelta(days=1)


@dataclass
class _AgentResults:
    """A check's queued results of agents that were cut off, by what is done with
    them."""

    # Late, with a newer one stored: dropped undecided.
    history: set[datetime] = field(default_factory=set)
    # Decided now: in time, or late with nothing newer to come.
    ready: set[datetime] = field(default_factory=set)
    # The agents that have results waiting: how the check is there is not known yet.
    waiting: set[UUID] = field(default_factory=set)
    # The history the next result decided is judged with.
    cut_offs: list[CutOff] = field(default_factory=list)

    def before(self, result: CheckResult) -> CutOff | None:
        """The history `result` is the first decided after, taken once."""
        for cut_off in self.cut_offs:
            if cut_off.until <= result.timestamp and cut_off.agent_id in (
                None,
                result.agent_id,
            ):
                self.cut_offs.remove(cut_off)
                return cut_off
        return None


class AlertDecisionCoreService:
    """Queues stored results for their alert decisions and decides them."""

    @staticmethod
    def decision_lock_key(check_id: UUID) -> int:
        """The advisory lock key a check's alert decisions are taken under
        (the check id's CRC-32, as the signed 32-bit integer the lock takes)."""
        return zlib.crc32(check_id.bytes) - 2**31

    @staticmethod
    @spanned()
    async def queue_report_results(
        db: AsyncSession,
        result_keys: Sequence[tuple[UUID, datetime]],
        *,
        delivery: ReportDelivery | None = None,
        agent: Agent | None = None,
        traces: Mapping[tuple[UUID, datetime], str] | None = None,
    ) -> int:
        """Queue the stored results an enabled alert evaluates, in the
        report's transaction; how many were queued.

        A check no alert evaluates queues nothing, and its results are never
        decided: an alert attached to it later decides the results stored
        after. The keys are those the report itself stored: a result stored
        before (a report sent again after its answer was lost) was queued then.

        `delivery` is what `agent` says of when the results were due. Of each
        check's late ones the newest alone is queued, for all it has sent of them,
        since a newer one is stored for every other; it waits for a live result
        (one is sent each report interval). While the agent says that more is to
        follow, all its results wait, up to `_LONGEST_WAIT`, so that a backlog is
        whole when it is judged; the report that says no more frees them.

        `traces` holds the trace each result was measured in, by its key, and the
        decision goes on with it.
        """
        alerted = await AlertCoverageCoreService.checks_with_result_alerts(
            db, {check_id for check_id, _ in result_keys}
        )
        keys = [key for key in result_keys if key[0] in alerted]
        if delivery is None or agent is None:
            await AlertDecisionCRUD.enqueue(db, keys, taken_over(keys, traces or {}))
            return len(keys)
        late: dict[UUID, list[datetime]] = {}
        in_time: list[tuple[UUID, datetime]] = []
        for check_id, timestamp in keys:
            if delivery.stored or (
                delivery.late_through is not None and timestamp <= delivery.late_through
            ):
                late.setdefault(check_id, []).append(timestamp)
            else:
                in_time.append((check_id, timestamp))
        now = utc_now()
        said = delivery.report_interval or 0
        wait = timedelta(
            seconds=GRACE_SECONDS
            + min(
                # Not one below 0, nor NaN, which JSON as Python reads it can carry.
                (said if said > 0 else 0)
                or agent.report_interval
                or _REPORT_INTERVAL_SECONDS,
                _LONGEST_WAIT.total_seconds() - GRACE_SECONDS,
            )
        )
        if delivery.stored_left:
            await AlertDecisionCRUD.more_to_follow(
                db, agent.id, now, wait, _LONGEST_WAIT
            )
            await AlertDecisionCRUD.enqueue_of_agent(
                db,
                [(check_id, AgentResult(at, agent.id)) for check_id, at in in_time],
                taken_over(in_time, traces or {}),
            )
        else:
            if late or delivery.stored_left is False:
                await AlertDecisionCRUD.all_sent(
                    db, agent.id, now, wait, late=bool(late)
                )
            await AlertDecisionCRUD.enqueue(
                db, in_time, taken_over(in_time, traces or {})
            )
        if late:
            sent = await AlertDecisionCRUD.take_late(db, agent.id, late)
            newest = []
            for check_id, stamps in late.items():
                if check_id in sent:
                    before = sent[check_id]
                    stamps += [before.timestamp, before.late_from or before.timestamp]
                newest.append(
                    (check_id, AgentResult(max(stamps), agent.id, min(stamps)))
                )
            await AlertDecisionCRUD.enqueue_of_agent(
                db,
                newest,
                taken_over(
                    [(check_id, each.timestamp) for check_id, each in newest],
                    traces or {},
                ),
            )
        return len(in_time) + len(late)

    @staticmethod
    @spanned()
    async def checks_awaiting_decision(db: AsyncSession, limit: int) -> list[UUID]:
        """Up to `limit` checks with results queued, the longest waiting first."""
        return await AlertDecisionCRUD.checks_with_queued(db, limit, utc_now())

    @staticmethod
    @spanned(ids=("check_id",))
    async def decide_check(db: AsyncSession, check_id: UUID, limit: int) -> int:
        """Decide the alerts of a check's oldest `limit` queued results, in
        the caller's transaction, which the caller commits.

        The check's decision lock is tried, never waited for: a check another
        transaction is deciding is left queued for the next pass. The check
        is locked FOR KEY SHARE (the order every writer of checks takes), and
        a check deleted meanwhile has nothing left to decide. Each queued
        result that is not stale (`_undecided`) is evaluated in its own
        savepoint, oldest first, against the decisions committed before it; a
        stale one is dropped, and so is a late one that is history; one that waits
        is left (`_sort_agent_results`). The queue entries taken are removed, and no
        other, and the cursor moved to the newest of them that an agent running
        the check reported, with the notification rows written.

        A check no enabled alert evaluates any longer (its alerts disabled,
        deleted or taken off it since its results were queued) has its whole
        queue dropped undecided and its cursor moved, so its queued rows
        never outlast the next pass: an alert that evaluates it again
        decides the results stored after.

        Returns:
            How many queued results were taken (0 when the lock was not had).
        """
        if not await AlertDecisionCRUD.try_lock_check(
            db, AlertDecisionCoreService.decision_lock_key(check_id)
        ):
            return 0
        if not await CheckCRUD.key_share_existing(db, [check_id]):
            return 0
        check = await CheckCRUD.get_by_id(db, check_id)
        if check is None:
            return 0
        running = await AgentAssignmentCoreService.agents_running(db, check)
        if not await AlertCoverageCoreService.checks_with_result_alerts(db, {check_id}):
            return await AlertDecisionCoreService._drop_queue(db, check_id, running)
        of_agents = await AlertDecisionCoreService._sort_agent_results(
            db, check, running
        )
        queued = await AlertDecisionCRUD.queued_for_check(db, check_id, limit)
        queued = sorted([*queued, *of_agents.ready])
        if not queued and not of_agents.history:
            return 0
        results = await CheckResultCRUD.list_for_check_at(db, check_id, queued)
        fresh, decided = await AlertDecisionCoreService._undecided(
            db, check, results, running
        )
        cover = await AlertDecisionCoreService._cover(db, check_id, fresh)
        holds, resting = await MaintenanceHoldCoreService.of_check(db, check_id)
        traces = (
            await AlertDecisionCRUD.traces_of(db, check_id, queued)
            if exporting()
            else {}
        )
        evaluated = 0
        for check_result in fresh:
            # swallowed-exceptions: one result's failed evaluation is logged with its id and rolled back to its savepoint; the check's later results must still be decided, and the queue must move past it
            try:
                async with (
                    following(
                        traces.get(check_result.timestamp),
                        "AlertDecisionCoreService",
                        "decide",
                        **AlertDecisionCoreService._about(check, check_result),
                    ),
                    db.begin_nested(),
                ):
                    await AlertEvaluationCoreService.evaluate_check_result(
                        db,
                        check_result,
                        decided=decided,
                        waiting=of_agents.waiting,
                        cut_off=AlertDecisionCoreService._with_held(
                            of_agents.before(check_result), holds
                        ),
                        cover=cover,
                        settling=MaintenanceHoldCoreService.settling(holds, running),
                        resting=resting,
                    )
                if cover:
                    holds, resting = await MaintenanceHoldCoreService.of_check(
                        db, check_id
                    )
                evaluated += 1
            except Exception as exc:
                record_exception_in_span(exc)
                logger.exception(
                    "Error evaluating alerts for check result",
                    extra={"check_result_id": str(check_result.id)},
                )
        await AlertDecisionCoreService._judge_after(db, check, running, of_agents)
        await AlertDecisionCRUD.dequeue(db, check_id, [*queued, *of_agents.history])
        of_running = [r.timestamp for r in results if r.agent_id in running]
        if of_running:
            await AlertDecisionCRUD.move_cursor(db, check_id, max(of_running))
        if len(fresh) < len(results):
            logger.info(
                "Stale results skipped: a newer one was decided first",
                extra={"check_id": str(check_id), "stale": len(results) - len(fresh)},
            )
        if of_agents.history:
            logger.info(
                "Late results not decided: a newer one says how the check is",
                extra={"check_id": str(check_id), "late": len(of_agents.history)},
            )
        if evaluated:
            logger.debug(
                "Decided alerts for check results",
                extra={"check_id": str(check_id), "alerts_evaluated": evaluated},
            )
        return len(queued) + len(of_agents.history)

    @staticmethod
    def _about(check: Check, result: CheckResult) -> dict[str, object]:
        """What a decision's span says of it."""
        return {
            "check.id": check.id,
            "check.name": check.display_name,
            "check.type": check.check_type,
            "check.success": result.success,
            "agent.id": result.agent_id,
        }

    @staticmethod
    @spanned(ids=("check_id",))
    async def judge_again(db: AsyncSession, check_id: UUID) -> bool:
        """Judge a check's alerts on its newest result once more, in the caller's
        transaction; whether they were judged.

        For a check that is down and stores its next result long after this one:
        what depends on the time alone (a resend, an outage a snooze or a
        provider's rate limit held back) is due before then. A check with results
        queued, or being decided, is left to the worker.
        """
        if not await AlertDecisionCRUD.try_lock_check(
            db, AlertDecisionCoreService.decision_lock_key(check_id)
        ):
            return False
        if not await CheckCRUD.key_share_existing(db, [check_id]):
            return False
        check = await CheckCRUD.get_by_id(db, check_id)
        holds, resting = await MaintenanceHoldCoreService.of_check(db, check_id)
        if (
            check is None
            # `judge_released` has the say of what a maintenance window held.
            or holds
            or not await AlertCoverageCoreService.checks_with_result_alerts(
                db, {check_id}
            )
            or await AlertDecisionCRUD.queued_for_check(db, check_id, 1)
        ):
            return False
        newest = await CheckResultCRUD.newest_result_times(db, [check_id])
        results = await CheckResultCRUD.list_for_check_at(
            db, check_id, list(newest.values())
        )
        result = (
            results[-1]
            if results
            else await AlertDecisionCoreService._as_it_stands(db, check)
        )
        if result is None or result.success:
            return False
        await AlertEvaluationCoreService.evaluate_check_result(
            db,
            result,
            again=True,
            cover=await AlertDecisionCoreService._cover(db, check_id, [result]),
            as_measured=False,
            resting=resting,
        )
        return True

    @staticmethod
    @spanned()
    async def checks_released(db: AsyncSession) -> list[UUID]:
        """The checks with a notification a maintenance window held and no longer
        does, for `judge_released`."""
        return await MaintenanceHoldCoreService.checks_released(db, utc_now())

    @staticmethod
    @spanned(ids=("check_id",))
    async def judge_released(db: AsyncSession, check_id: UUID) -> bool:
        """Judge a check's alerts on its newest result once no maintenance window
        holds them any longer, in the caller's transaction; whether they were judged.

        An outage that goes on is told now, whenever the check runs next. While no
        result says how the check is since it was last changed, by an agent that runs
        it now, what was held stays owed. One told before the window and over since gets its end, one that followed it inside
        the window told as a new one: what came in meanwhile is the history the
        result is judged with (`CutOff`), as a cut-off agent's is. A check with
        results queued, or being decided, is left for the next pass.
        """
        if not await AlertDecisionCRUD.try_lock_check(
            db, AlertDecisionCoreService.decision_lock_key(check_id)
        ):
            return False
        if not await CheckCRUD.key_share_existing(db, [check_id]):
            return False
        now = utc_now()
        check = await CheckCRUD.get_by_id(db, check_id)
        if (
            check is None
            or await AlertDecisionCRUD.queued_for_check(db, check_id, 1)
            or await AlertDecisionCRUD.of_agents(db, check_id, now)
        ):
            return False
        holds, resting = await MaintenanceHoldCoreService.of_check(db, check_id)
        due = await MaintenanceHoldCoreService.due(db, holds, now)
        if not due:
            return False
        since = min(hold.since for hold in due)
        spoken_for = await MaintenanceHoldCoreService.spoken_for(db, check)
        if spoken_for is None:
            return False
        newest = await AlertDecisionCoreService._newest_of_each(db, check, now, since)
        results = [
            result
            for result in newest
            if spoken_for.by(result.agent_id, result.timestamp)
        ]
        # Of several agents, those that have not run it since it was changed: what they
        # last said is of the check as it was.
        unspoken = frozenset(
            result.agent_id
            for result in newest
            if check.assignment_mode == AssignmentMode.REPLICATE
            and result.agent_id in spoken_for.agent_ids
        ) - {result.agent_id for result in results}
        due = [hold for hold in due if hold.agent_id not in unspoken]
        if not results or not due:
            return False
        await MaintenanceHoldCoreService.release(db, due, now)
        if not await AlertCoverageCoreService.checks_with_result_alerts(db, {check_id}):
            return False
        await MaintenanceHoldCoreService.keep_for(db, due, unspoken)
        cover = await AlertDecisionCoreService._cover(db, check_id, results)
        # Oldest first, so each agent's newest is what is kept.
        known = {result.agent_id: result.timestamp for result in results}
        for result in results:
            await AlertEvaluationCoreService.evaluate_check_result(
                db,
                result,
                decided=known,
                cut_off=AlertDecisionCoreService._with_held(None, due),
                again=True,
                cover=cover,
                as_measured=False,
                settling=unspoken,
                resting=resting,
            )
        return True

    @staticmethod
    def _with_held(
        cut_off: CutOff | None, holds: Sequence[MaintenanceHold]
    ) -> CutOff | None:
        """The history a result is judged with: what a cut-off agent sent late, and
        what maintenance windows held of the check until now."""
        if not holds:
            return cut_off
        since = min(hold.since for hold in holds)
        if cut_off is None:
            return CutOff(since, since, None)
        return replace(cut_off, since=min(since, cut_off.since))

    @staticmethod
    @spanned()
    async def _newest_of_each(
        db: AsyncSession, check: Check, now: datetime, since: datetime
    ) -> list[CheckResult]:
        """What says how the check is now, oldest first: the newest result of each
        agent that runs a replicate check, and the newest of any other. Where that is a
        timeout, which says nothing of a latency or a certificate, the newest that got
        an answer after `since` goes before it."""
        if check.assignment_mode == AssignmentMode.REPLICATE:
            speaking = await AgentAssignmentCoreService.agents_running(db, check)
            newest = await AlertCRUD.latest_results_by_agent(
                db, check.id, speaking, at_or_before=now + RESULT_CLOCK_TOLERANCE
            )
        else:
            times = await CheckResultCRUD.newest_result_times(db, [check.id])
            newest = await CheckResultCRUD.list_for_check_at(
                db, check.id, list(times.values())
            )
            if not newest:
                standing = await AlertDecisionCoreService._as_it_stands(db, check)
                return [standing] if standing is not None else []
        silent = [result.agent_id for result in newest if result.latency_ms is None]
        answered = (
            await AlertCRUD.latest_results_by_agent(
                db,
                check.id,
                silent,
                at_or_before=now + RESULT_CLOCK_TOLERANCE,
                with_latency=True,
            )
            if silent
            else []
        )
        return sorted(
            [*newest, *(result for result in answered if result.timestamp > since)],
            key=lambda result: result.timestamp,
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def _cover(
        db: AsyncSession,
        check_id: UUID,
        results: Sequence[CheckResult],
    ) -> Cover:
        """What maintenance windows cover of a check from the first of `results` to
        now, by the agents that run it or sent them."""
        now = utc_now()
        return await MaintenanceCoverCoreService.cover(
            db,
            [
                now,
                *(
                    max(now - _LONGEST_WINDOW, min(result.timestamp, now))
                    for result in results
                ),
            ],
            [check_id],
            {result.agent_id for result in results},
        )

    @staticmethod
    @spanned()
    async def _as_it_stands(db: AsyncSession, check: Check) -> CheckResult | None:
        """A heartbeat's last result as its own row keeps it, once retention has
        dropped the stored one; never stored again. None for any other check."""
        heartbeat = await HeartbeatCRUD.get(db, check.id)
        if (
            heartbeat is None
            or heartbeat.last_success is None
            or heartbeat.last_result_at is None
        ):
            return None
        result = CheckResult(
            id=uuid4(),
            check_id=check.id,
            agent_id=check.agent_id,
            timestamp=heartbeat.last_result_at,
            success=heartbeat.last_success,
            error="The job has not reported a good run since",
        )
        CheckResultCRUD.attach_unstored(result, check)
        return result

    @staticmethod
    @spanned()
    async def _judge_after(
        db: AsyncSession,
        check: Check,
        running: Collection[UUID],
        of_agents: _AgentResults,
    ) -> None:
        """Judge the check's newest result again with the history that arrived after
        it was decided: a sibling's had to be waited for, or the agent is from before
        it said that more was to follow. It is judged as the check now is."""
        if not of_agents.cut_offs:
            return
        newest = {
            result.agent_id: result
            for result in await AlertCRUD.latest_results_by_agent(
                db,
                check.id,
                {
                    *running,
                    *(cut.agent_id for cut in of_agents.cut_offs if cut.agent_id),
                },
                at_or_before=utc_now() + RESULT_CLOCK_TOLERANCE,
            )
        }
        known = {who: result.timestamp for who, result in newest.items()}
        holds, resting = await MaintenanceHoldCoreService.of_check(db, check.id)
        cover = await AlertDecisionCoreService._cover(
            db, check.id, list(newest.values())
        )
        for cut_off in of_agents.cut_offs:
            result = max(
                (
                    each
                    for who, each in newest.items()
                    if cut_off.agent_id in (None, who)
                ),
                key=lambda each: each.timestamp,
                default=None,
            )
            if result is None or result.timestamp <= cut_off.until:
                continue
            # swallowed-exceptions: a failed evaluation is logged with its id and rolled back to its savepoint; the queue must move past the history
            try:
                async with (
                    following(
                        None,
                        "AlertDecisionCoreService",
                        "judge_after",
                        **AlertDecisionCoreService._about(check, result),
                    ),
                    db.begin_nested(),
                ):
                    await AlertEvaluationCoreService.evaluate_check_result(
                        db,
                        result,
                        decided=known,
                        cut_off=AlertDecisionCoreService._with_held(cut_off, holds),
                        again=True,
                        cover=cover,
                        settling=MaintenanceHoldCoreService.settling(holds, running),
                        resting=resting,
                    )
            except Exception as exc:
                record_exception_in_span(exc)
                logger.exception(
                    "Error judging a check again after its late results",
                    extra={"check_id": str(check.id)},
                )

    @staticmethod
    @spanned()
    async def _sort_agent_results(
        db: AsyncSession, check: Check, running: Collection[UUID]
    ) -> _AgentResults:
        """What is done with each of the check's queued results of agents that were
        cut off.

        Those of an agent with more to follow wait, late or in time. Of the others,
        the ones in time are decided. The late ones are history once a newer result
        is stored; else the newest waits a little for one, then is decided as it
        stands, the others its history. A newer result is one of the same agent for
        one of the several that each run a replicate check, and of any agent for a
        check one agent at a time speaks for (or an agent that does not run it now).

        No late one is taken while any agent's results of the check wait: whether an
        outage told before the cut ended in it is read from every agent's results.
        """
        sorted_out = _AgentResults()
        rows = await AlertDecisionCRUD.of_agents(db, check.id, utc_now())
        if not rows:
            return sorted_out
        each_runs = check.assignment_mode == AssignmentMode.REPLICATE
        late: dict[UUID | None, list[AgentResult]] = {}
        for row in rows:
            if row.more:
                sorted_out.waiting.add(row.agent_id)
            elif row.late_from is None:
                sorted_out.ready.add(row.timestamp)
            else:
                own_word = each_runs and row.agent_id in running
                late.setdefault(row.agent_id if own_word else None, []).append(row)
        if not late:
            return sorted_out
        newest_of: dict[UUID | None, datetime] = {
            result.agent_id: result.timestamp
            for result in await AlertCRUD.latest_results_by_agent(
                db,
                check.id,
                [agent_id for agent_id in late if agent_id],
                at_or_before=utc_now() + RESULT_CLOCK_TOLERANCE,
            )
        }
        if None in late:
            newest = await CheckResultCRUD.newest_result_times(db, [check.id])
            if check.id in newest:
                newest_of[None] = newest[check.id]
        # One retention has dropped since is history.
        followed = {
            agent_id
            for agent_id, group in late.items()
            if (at := newest_of.get(agent_id)) is None or at > group[-1].timestamp
        }
        for agent_id, group in late.items():
            if agent_id not in followed and group[-1].settling:
                sorted_out.waiting.update(row.agent_id for row in group)
        if sorted_out.waiting:
            return sorted_out
        for agent_id, group in late.items():
            last = group[-1]
            if agent_id not in followed:
                sorted_out.ready.add(last.timestamp)
            sorted_out.history |= {row.timestamp for row in group} - sorted_out.ready
            since = min(row.late_from or row.timestamp for row in group)
            sorted_out.cut_offs.append(CutOff(since, last.timestamp, agent_id))
        return sorted_out

    @staticmethod
    @spanned()
    async def _undecided(
        db: AsyncSession,
        check: Check,
        results: Sequence[CheckResult],
        running: Collection[UUID],
    ) -> tuple[list[CheckResult], dict[UUID, datetime]]:
        """The queued results that still say something, and how far each agent
        judged in its own order has been decided.

        A result is stale once a newer one of the same runs was decided. The
        agents of a replicate check each run it, so each is judged in its own
        order, whatever its siblings' stamps say. Any other check is run by one
        agent at a time: its order is the check's cursor, moved by the agents
        that run it alone. An agent that does not run it now (a stand-in's last
        batch, or one of the pool that never ran it) is held to its own order
        too, and moves nothing.
        """
        replicate = check.assignment_mode == AssignmentMode.REPLICATE
        reporting = {result.agent_id for result in results}
        decided = await AlertDecisionCRUD.decided_by_agent(
            db,
            check.id,
            reporting | set(running) if replicate else reporting - set(running),
        )
        cursor = None if replicate else await AlertDecisionCRUD.get_cursor(db, check.id)

        def stale(result: CheckResult) -> bool:
            return any(
                through is not None and result.timestamp <= through
                for through in (cursor, decided.get(result.agent_id))
            )

        return [result for result in results if not stale(result)], decided

    @staticmethod
    @spanned(ids=("check_id",))
    async def _drop_queue(
        db: AsyncSession, check_id: UUID, running: Collection[UUID]
    ) -> int:
        """Drop every queued result of a check undecided, its cursor moved to
        the newest of the agents that run it; how many were dropped."""
        newest = await AlertDecisionCRUD.newest_queued_of(db, check_id, running)
        dropped = await AlertDecisionCRUD.clear_queue(db, check_id)
        if not dropped:
            return 0
        if newest is not None:
            await AlertDecisionCRUD.move_cursor(db, check_id, newest)
        logger.info(
            "Queued results dropped: no enabled alert evaluates the check",
            extra={"check_id": str(check_id), "dropped": dropped},
        )
        return dropped
