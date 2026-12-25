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
"""

import zlib
from collections.abc import Collection, Sequence
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.alert_decision_crud import AlertDecisionCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert_decision")


class AlertDecisionCoreService:
    """Queues stored results for their alert decisions and decides them."""

    @staticmethod
    def decision_lock_key(check_id: UUID) -> int:
        """The advisory lock key a check's alert decisions are taken under
        (the check id's CRC-32, as the signed 32-bit integer the lock takes)."""
        return zlib.crc32(check_id.bytes) - 2**31

    @staticmethod
    async def queue_report_results(
        db: AsyncSession, result_keys: Sequence[tuple[UUID, datetime]]
    ) -> int:
        """Queue the stored results an enabled alert evaluates, in the
        report's transaction; how many were queued.

        A check no alert evaluates queues nothing, and its results are never
        decided: an alert attached to it later decides the results stored
        after. The keys are those the report itself stored: a result stored
        before (a report sent again after its answer was lost) was queued then.
        """
        alerted = await AlertCoverageCoreService.checks_with_result_alerts(
            db, {check_id for check_id, _ in result_keys}
        )
        keys = [key for key in result_keys if key[0] in alerted]
        await AlertDecisionCRUD.enqueue(db, keys)
        return len(keys)

    @staticmethod
    async def checks_awaiting_decision(db: AsyncSession, limit: int) -> list[UUID]:
        """Up to `limit` checks with results queued, the longest waiting first."""
        return await AlertDecisionCRUD.checks_with_queued(db, limit)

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
        stale one is dropped. The queue entries taken are removed, and no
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
        queued = await AlertDecisionCRUD.queued_for_check(db, check_id, limit)
        if not queued:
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
                        db, check_result, decided=decided
                    )
                evaluated += 1
            except Exception:
                logger.exception(
                    "Error evaluating alerts for check result",
                    extra={"check_result_id": str(check_result.id)},
                )
        await AlertDecisionCRUD.dequeue(db, check_id, queued)
        of_running = [r.timestamp for r in results if r.agent_id in running]
        if of_running:
            await AlertDecisionCRUD.move_cursor(db, check_id, max(of_running))
        if len(fresh) < len(results):
            logger.info(
                "Stale results skipped: a newer one was decided first",
                extra={"check_id": str(check_id), "stale": len(results) - len(fresh)},
            )
        if evaluated:
            logger.debug(
                "Decided alerts for check results",
                extra={"check_id": str(check_id), "alerts_evaluated": evaluated},
            )
        return len(queued)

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
