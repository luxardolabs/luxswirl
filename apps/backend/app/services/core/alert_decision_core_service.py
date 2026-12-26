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
order. While it says that more is to follow, its results wait (`_sort_waiting`), and
are then decided together. Its late results of a check are history once a newer one is
stored: they are never decided, so an outage that began and ended meanwhile sends
nothing. The first result decided after them is judged with them behind it: the end
of an outage told before the cut is told, and one still going on is.
"""

import zlib
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock_lead import RESULT_CLOCK_TOLERANCE
from app.core.datetime_utils import utc_now
from app.core.liveness import GRACE_SECONDS
from app.crud.alert_crud import AlertCRUD
from app.crud.alert_decision_crud import AlertDecisionCRUD, WaitingResult
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode
from app.schemas.check_outage_schema import CutOff
from app.schemas.check_result_schema import ReportDelivery
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert_decision")

# How often an agent reports when it has no interval of its own.
_REPORT_INTERVAL_SECONDS = 10
# The least two instants the database holds can differ by.
_INSTANT = timedelta(microseconds=1)


@dataclass
class _Waiting:
    """A check's queued results that wait or are late, by what is done with them."""

    # Left queued: more of their agent's are to follow.
    held: set[datetime] = field(default_factory=set)
    # Late, with a newer one stored: dropped undecided.
    history: set[datetime] = field(default_factory=set)
    # Late, the newest there is, and nothing more came: decided as it stands.
    ready: set[datetime] = field(default_factory=set)
    # Each agent's span of results that say nothing, or not yet.
    unspoken: dict[UUID, tuple[datetime, datetime]] = field(default_factory=dict)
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
    async def queue_report_results(
        db: AsyncSession,
        result_keys: Sequence[tuple[UUID, datetime]],
        *,
        delivery: ReportDelivery | None = None,
        agent: Agent | None = None,
    ) -> int:
        """Queue the stored results an enabled alert evaluates, in the
        report's transaction; how many were queued.

        A check no alert evaluates queues nothing, and its results are never
        decided: an alert attached to it later decides the results stored
        after. The keys are those the report itself stored: a result stored
        before (a report sent again after its answer was lost) was queued then.

        `delivery` is what `agent` says of when the results were due. Of each
        check's late ones the newest alone is queued, since a newer one is stored
        for every other, and it waits for a live result (one is sent each report
        interval). While the agent says that more is to follow, all its results
        wait, each report putting off when they are due, so that a backlog is
        whole when it is judged; the report that says no more frees them.
        """
        alerted = await AlertCoverageCoreService.checks_with_result_alerts(
            db, {check_id for check_id, _ in result_keys}
        )
        keys = [key for key in result_keys if key[0] in alerted]
        if delivery is None or agent is None:
            await AlertDecisionCRUD.enqueue(db, keys)
            return len(keys)
        due_at = utc_now() + timedelta(
            seconds=GRACE_SECONDS + (agent.report_interval or _REPORT_INTERVAL_SECONDS)
        )
        late: dict[UUID, list[datetime]] = {}
        in_time: list[tuple[UUID, datetime]] = []
        for check_id, timestamp in keys:
            if delivery.stored or (
                delivery.late_through is not None and timestamp <= delivery.late_through
            ):
                late.setdefault(check_id, []).append(timestamp)
            else:
                in_time.append((check_id, timestamp))
        waiting = [
            (check_id, WaitingResult(max(stamps), agent.id, due_at, min(stamps)))
            for check_id, stamps in late.items()
        ]
        if delivery.stored_left:
            waiting += [
                (check_id, WaitingResult(timestamp, agent.id, due_at))
                for check_id, timestamp in in_time
            ]
        else:
            await AlertDecisionCRUD.enqueue(db, in_time)
        if delivery.stored_left is not None:
            await AlertDecisionCRUD.set_waiting(
                db, agent.id, due_at, due_at if delivery.stored_left else None
            )
        await AlertDecisionCRUD.enqueue_waiting(db, waiting)
        return len(in_time) + len(late)

    @staticmethod
    async def checks_awaiting_decision(db: AsyncSession, limit: int) -> list[UUID]:
        """Up to `limit` checks with results queued, the longest waiting first."""
        return await AlertDecisionCRUD.checks_with_queued(db, limit, utc_now())

    @staticmethod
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
        is left (`_sort_waiting`). The queue entries taken are removed, and no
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
        waiting = await AlertDecisionCoreService._sort_waiting(db, check, running)
        queued = await AlertDecisionCRUD.queued_for_check(
            db,
            check_id,
            limit,
            waiting=waiting.held | waiting.history | waiting.ready,
        )
        queued = sorted([*queued, *waiting.ready])
        if not queued and not waiting.history:
            return 0
        results = await CheckResultCRUD.list_for_check_at(db, check_id, queued)
        fresh, decided = await AlertDecisionCoreService._undecided(
            db, check, results, running
        )
        evaluated = 0
        for check_result in fresh:
            # swallowed-exceptions: one result's failed evaluation is logged with its id and rolled back to its savepoint; the check's later results must still be decided, and the queue must move past it
            try:
                async with db.begin_nested():
                    await AlertEvaluationCoreService.evaluate_check_result(
                        db,
                        check_result,
                        decided=decided,
                        unspoken=waiting.unspoken,
                        cut_off=waiting.before(check_result),
                    )
                evaluated += 1
            except Exception:
                logger.exception(
                    "Error evaluating alerts for check result",
                    extra={"check_result_id": str(check_result.id)},
                )
        await AlertDecisionCoreService._judge_after(
            db, check, running, waiting, decided
        )
        await AlertDecisionCRUD.dequeue(db, check_id, [*queued, *waiting.history])
        of_running = [r.timestamp for r in results if r.agent_id in running]
        if of_running:
            await AlertDecisionCRUD.move_cursor(db, check_id, max(of_running))
        if len(fresh) < len(results):
            logger.info(
                "Stale results skipped: a newer one was decided first",
                extra={"check_id": str(check_id), "stale": len(results) - len(fresh)},
            )
        if waiting.history:
            logger.info(
                "Late results not decided: a newer one says how the check is",
                extra={"check_id": str(check_id), "late": len(waiting.history)},
            )
        if evaluated:
            logger.debug(
                "Decided alerts for check results",
                extra={"check_id": str(check_id), "alerts_evaluated": evaluated},
            )
        return len(queued) + len(waiting.history)

    @staticmethod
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
        if (
            check is None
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
        await AlertEvaluationCoreService.evaluate_check_result(db, result, again=True)
        return True

    @staticmethod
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
    async def _judge_after(
        db: AsyncSession,
        check: Check,
        running: Collection[UUID],
        waiting: _Waiting,
        decided: dict[UUID, datetime],
    ) -> None:
        """Judge the check's newest result again with the history that arrived after
        it was decided (an agent from before it said that more was to follow)."""
        for cut_off in waiting.cut_offs:
            results = await AlertCRUD.latest_results_by_agent(
                db,
                check.id,
                [cut_off.agent_id] if cut_off.agent_id else running,
                at_or_before=utc_now() + RESULT_CLOCK_TOLERANCE,
            )
            result = max(results, key=lambda each: each.timestamp, default=None)
            if result is None or result.timestamp <= cut_off.until:
                continue
            # swallowed-exceptions: a failed evaluation is logged with its id and rolled back to its savepoint; the queue must move past the history
            try:
                async with db.begin_nested():
                    await AlertEvaluationCoreService.evaluate_check_result(
                        db,
                        result,
                        decided=decided,
                        unspoken=waiting.unspoken,
                        cut_off=cut_off,
                        again=True,
                    )
            except Exception:
                logger.exception(
                    "Error judging a check again after its late results",
                    extra={"check_id": str(check.id)},
                )

    @staticmethod
    async def _sort_waiting(
        db: AsyncSession, check: Check, running: Collection[UUID]
    ) -> _Waiting:
        """What is done with each of the check's results that wait or are late.

        One in time waits until it is due. The late ones are taken together: they
        wait while a newer one does, or while the newest of them does; they are
        history once a newer result is stored; else the newest is decided as it
        stands, the others its history. A newer result is one of the same agent
        for one of the several that each run a replicate check, and of any agent
        for a check one agent at a time speaks for (or an agent that does not run
        it now).

        Until one of an agent's results is decided after them, its results here
        are `unspoken`: a sibling's result is judged with that agent as it was
        before it was cut off, never by its history.
        """
        sorted_out = _Waiting()
        rows = await AlertDecisionCRUD.waiting_for_check(db, check.id)
        if not rows:
            return sorted_out
        now = utc_now()
        each_runs = check.assignment_mode == AssignmentMode.REPLICATE
        groups: dict[UUID | None, list[WaitingResult]] = {}
        for row in rows:
            own_word = each_runs and row.agent_id in running
            groups.setdefault(row.agent_id if own_word else None, []).append(row)
        newest_of: dict[UUID | None, datetime] = {
            result.agent_id: result.timestamp
            for result in await AlertCRUD.latest_results_by_agent(
                db,
                check.id,
                [agent_id for agent_id in groups if agent_id],
                at_or_before=now + RESULT_CLOCK_TOLERANCE,
            )
        }
        if None in groups:
            newest = await CheckResultCRUD.newest_result_times(db, [check.id])
            if check.id in newest:
                newest_of[None] = newest[check.id]

        for agent_id, group in groups.items():
            held = [row for row in group if row.late_from is None and row.due_at > now]
            sorted_out.held.update(row.timestamp for row in held)
            late = [row for row in group if row.late_from is not None]
            end = _INSTANT
            if late:
                last = late[-1]
                stamps = {row.timestamp for row in late}
                newest_at = newest_of.get(agent_id)
                followed = newest_at is None or newest_at > last.timestamp
                if any(row.timestamp > last.timestamp for row in held) or (
                    not followed and last.due_at > now
                ):
                    sorted_out.held |= stamps
                else:
                    if not followed:
                        sorted_out.ready.add(last.timestamp)
                        end = timedelta(0)
                    sorted_out.history |= stamps - sorted_out.ready
                    since = min(row.late_from or row.timestamp for row in late)
                    sorted_out.cut_offs.append(CutOff(since, last.timestamp, agent_id))
            for row in [*held, *late]:
                since, until = sorted_out.unspoken.get(
                    row.agent_id, (row.timestamp, row.timestamp)
                )
                sorted_out.unspoken[row.agent_id] = (
                    min(since, row.late_from or row.timestamp),
                    max(until, row.timestamp + end),
                )
        return sorted_out

    @staticmethod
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
