"""
Heartbeats - checks no agent runs: a job calls an address of its own when it ends.

A call is stored as an ordinary result of the check, and so is the call that
never came, so alerts, recoveries, history, uptime and status pages read a
heartbeat as they read any check. The results are owned by the built-in agent
row (`AgentCRUD.get_or_create_server_agent`).

The pass that notices a missed call runs every minute. While a job stays silent
it stores one failure a period; between two of them its alerts are judged again
every minute, so a resend, or one held back by a snooze, waits for no result.
"""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    CheckNotFoundException,
    HeartbeatBusyException,
    ValidationException,
)
from app.core.heartbeat_token import (
    heartbeat_digest,
    is_heartbeat_token,
    new_heartbeat_token,
)
from app.core.missed_call import missed_call_metrics
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_crud import DEFAULT_PERIOD_SECONDS, HeartbeatCRUD
from app.db import worker_session
from app.models.check_model import Check
from app.models.enum_model import CheckType
from app.models.heartbeat_model import HEARTBEAT_TARGET, Heartbeat
from app.schemas.check_schema import CheckUpdate
from app.schemas.heartbeat_schema import HeartbeatCreate, HeartbeatUpdate
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.alert_evaluation_core_service import (
    SILENCE_TRIGGER_TYPES,
    AlertEvaluationCoreService,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.heartbeat")

FAILED_RUN = "The job reported a failed run"

# When this server process began: before it, no job's call could reach it.
_SERVER_STARTED = utc_now()


def span_text(seconds: float) -> str:
    """A length of time as a person says it, in its largest whole unit."""
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 72 else f"{hours // 24} days"


class HeartbeatCoreService:
    """Makes heartbeats, and records their calls and missed deadlines."""

    @staticmethod
    def period(check: Check) -> int:
        """How often the job runs, in seconds."""
        return check.interval_seconds or DEFAULT_PERIOD_SECONDS

    @staticmethod
    async def create(db: AsyncSession, data: HeartbeatCreate) -> tuple[Check, str]:
        """A new heartbeat and its token. Its first call is waited for from now.

        Raises:
            CheckNameTakenException: Another heartbeat has its name.
            ValidationException: It may not depend on the check it names.
            CheckBusyException: Another write holds that check, or changes chains.
        """
        parent_id = data.depends_on_check_id
        if parent_id is not None:
            # The parent first, as `CheckCoreService.create_check` holds it.
            await CheckDependencyCoreService.hold(db, {parent_id})
            if not await CheckCRUD.hold_existing(db, [parent_id]):
                raise ValidationException(f"Parent check {parent_id} not found")
        token = new_heartbeat_token()
        now = utc_now()
        check = await CheckCRUD.add_check(
            db,
            Check(
                agent_id=await AgentCRUD.get_or_create_server_agent(db),
                display_name=data.display_name,
                check_type=CheckType.HEARTBEAT,
                target=HEARTBEAT_TARGET,
                description=data.description,
                interval_seconds=data.period_seconds,
                tags=data.tags,
                enabled=data.enabled,
            ),
        )
        await HeartbeatCRUD.save(
            db,
            Heartbeat(
                check_id=check.id,
                token_hash=heartbeat_digest(token),
                token=token,
                grace_seconds=data.grace_seconds,
                waiting_since=now,
                due_at=now
                + timedelta(seconds=data.period_seconds + data.grace_seconds),
            ),
        )
        if parent_id is not None:
            await CheckDependencyCoreService.link(db, check, parent_id)
        return check, token

    @staticmethod
    async def update(db: AsyncSession, check_id: UUID, data: HeartbeatUpdate) -> None:
        """Change what `data` sends. A period or grace that differs dates the next
        deadline from what the wait counts from, never sooner than a whole grace from now, so
        the change itself never brings the check down, nor, while it is down, than
        a period from now, so it adds no missed one. One it enables is waited for
        afresh.

        Raises:
            CheckNotFoundException: No heartbeat has this id.
            CheckNameTakenException: Another heartbeat has the name.
            ValidationException: It may not depend on the check it names.
            CheckBusyException: Another write holds it, or that check.
        """
        sent = data.model_dump(exclude_unset=True)
        grace = sent.pop("grace_seconds", None)
        period = sent.pop("period_seconds", None)
        check, heartbeat = await HeartbeatCoreService._held_to_write(
            db, check_id, data.depends_on_check_id
        )
        was_enabled = check.enabled
        if sent:
            check = await CheckCoreService.update_check(
                db, check_id, CheckUpdate(**sent), guarded=False
            )
        runs_every = HeartbeatCoreService.period(check)
        period, grace = period or runs_every, grace or heartbeat.grace_seconds
        if (period, grace) == (runs_every, heartbeat.grace_seconds):
            return
        now = utc_now()
        since = heartbeat.waiting_since
        if check.enabled and not was_enabled:
            since = now
        down = heartbeat.last_success is False
        check.interval_seconds, heartbeat.grace_seconds = period, grace
        heartbeat.due_at = max(
            since + HeartbeatCoreService._allowed(check, heartbeat),
            now + timedelta(seconds=period if down else grace),
        )
        await CheckCRUD.save_check(db, check)
        await HeartbeatCRUD.save(db, heartbeat)

    @staticmethod
    async def replace_token(db: AsyncSession, check_id: UUID) -> None:
        """Give the heartbeat a new token; the old one is no address from then on.

        Raises:
            CheckNotFoundException: No heartbeat has this id.
            CheckBusyException: Another write holds it.
        """
        _, heartbeat = await HeartbeatCoreService._held_to_write(db, check_id)
        heartbeat.token = new_heartbeat_token()
        heartbeat.token_hash = heartbeat_digest(heartbeat.token)
        await HeartbeatCRUD.save(db, heartbeat)

    @staticmethod
    async def _held_to_write(
        db: AsyncSession, check_id: UUID, parent_id: UUID | None = None
    ) -> tuple[Check, Heartbeat]:
        """The check and its heartbeat, held for a change of both; with them the check
        it is newly to depend on, as `CheckCoreService.update_check` holds one."""
        linking: list[UUID] = []
        if parent_id is not None:
            stored = await CheckCRUD.get_as_stored(db, check_id)
            if stored is not None and stored.depends_on_check_id != parent_id:
                linking = [parent_id]
                await CheckDependencyCoreService.hold(db, {check_id, parent_id})
        held = await CheckCRUD.hold_rows(db, [check_id], key_share_ids=linking)
        if held is None:
            raise CheckBusyException()
        heartbeat = await HeartbeatCRUD.lock(db, check_id)
        if check_id not in held or heartbeat is None:
            raise CheckNotFoundException("heartbeats", str(check_id))
        if (
            parent_id is not None
            and not linking
            and held[check_id].depends_on_check_id != parent_id
        ):
            # It was moved off the check meanwhile, which is not held.
            raise CheckBusyException()
        return held[check_id], heartbeat

    @staticmethod
    async def is_address(db: AsyncSession, token: str) -> bool:
        """Whether `token` is in the address of a heartbeat."""
        return (
            is_heartbeat_token(token)
            and await HeartbeatCRUD.check_id_of(db, heartbeat_digest(token)) is not None
        )

    @staticmethod
    async def record_call(
        db: AsyncSession, token: str, *, failed: bool, output: str | None = None
    ) -> bool:
        """Record the job's call, with the `output` it sent of a failure; whether the
        token is a heartbeat's address. A disabled one takes the call and stores no
        result.

        Raises:
            HeartbeatBusyException: See `_hold`; the call was not taken.
        """
        check_id = await HeartbeatCRUD.check_id_of(db, heartbeat_digest(token))
        if check_id is None:
            return False
        held = await HeartbeatCoreService._hold(db, check_id)
        if held is None:
            return False
        check, heartbeat = held
        now = utc_now()
        await HeartbeatCRUD.move_deadline(
            db, check_id, now + HeartbeatCoreService._allowed(check, heartbeat), now
        )
        if check.enabled:
            await HeartbeatCoreService._store(
                db, check, now, error=FAILED_RUN if failed else None, output=output
            )
        return True

    @staticmethod
    async def overdue(
        db: AsyncSession, now: datetime, *, started_at: datetime
    ) -> list[UUID]:
        """The enabled heartbeats whose call has not come in time."""
        return await HeartbeatCRUD.overdue(db, now, started_at=started_at)

    @staticmethod
    async def record_missed(db: AsyncSession, check_id: UUID, now: datetime) -> bool:
        """Store that a heartbeat's call did not come, unless it came meanwhile."""
        held = await HeartbeatCoreService._hold(db, check_id)
        if held is None:
            return False
        check, heartbeat = held
        if heartbeat.due_at >= now or not check.enabled:
            return False
        period = HeartbeatCoreService.period(check)
        was_due = heartbeat.due_at - timedelta(seconds=heartbeat.grace_seconds)
        since = (
            f"for {span_text((now - heartbeat.last_call_at).total_seconds())}"
            if heartbeat.last_call_at
            else "since it was made"
        )
        await HeartbeatCRUD.move_deadline(db, check_id, now + timedelta(seconds=period))
        await HeartbeatCoreService._store(
            db,
            check,
            now,
            error=f"No call {since}, expected every {span_text(period)}",
            metrics=missed_call_metrics(was_due),
        )
        return True

    @staticmethod
    async def _hold(db: AsyncSession, check_id: UUID) -> tuple[Check, Heartbeat] | None:
        """The check and its heartbeat, held in the order a delete takes them.

        Raises:
            HeartbeatBusyException: Another write is deleting the check.
        """
        try:
            held = await CheckCRUD.hold_existing(db, [check_id])
        except CheckBusyException:
            raise HeartbeatBusyException() from None
        if not held:
            return None
        heartbeat = await HeartbeatCRUD.lock(db, check_id)
        check = await CheckCRUD.get_by_id(db, check_id)
        if heartbeat is None or check is None:
            return None
        return check, heartbeat

    @staticmethod
    def _allowed(check: Check, heartbeat: Heartbeat) -> timedelta:
        """How long after a call the next is missed."""
        return timedelta(
            seconds=HeartbeatCoreService.period(check) + heartbeat.grace_seconds
        )

    @staticmethod
    async def _store(
        db: AsyncSession,
        check: Check,
        at: datetime,
        *,
        error: str | None,
        output: str | None = None,
        metrics: str | None = None,
    ) -> None:
        """Store a result, how the check stands by it, and queue it for the check's
        alerts, in one transaction. The first since it was enabled is judged
        afresh: an outage told before it was disabled says nothing of one now."""
        heartbeat = await HeartbeatCRUD.get(db, check.id)
        if heartbeat is not None and heartbeat.last_success is None:
            for alert, _ in await AlertCoverageCoreService.alerts_on_check(db, check):
                if alert.trigger_type not in SILENCE_TRIGGER_TYPES:
                    await AlertEvaluationCoreService.start_afresh(db, alert, [check.id])
        await HeartbeatCRUD.record_standing(db, check.id, success=error is None, at=at)
        stored = await CheckResultCRUD.bulk_insert_idempotent(
            db,
            [
                {
                    "id": uuid4(),
                    "timestamp": at,
                    "agent_id": check.agent_id,
                    "check_id": check.id,
                    "success": error is None,
                    "error": error,
                    "response_data": output,
                    "metrics": metrics,
                }
            ],
        )
        for result in stored:
            try:
                MetricsCollectorCoreService.update_check_result(
                    result, check, check.agent
                )
            # swallowed-exceptions: a gauge; the result is stored, and must be told.
            except Exception:
                logger.exception("Error updating Prometheus metrics")
        await AlertDecisionCoreService.queue_report_results(
            db, [(result.check_id, result.timestamp) for result in stored]
        )


async def check_heartbeats() -> dict[str, int]:
    """Scheduler job: store each call that did not come, then judge the alerts of
    each heartbeat that is down again, each in its own transaction, so one that
    fails keeps none of the others from being told."""
    now = utc_now()
    counts = {"missed": 0, "failed": 0}
    async with worker_session() as db:
        overdue = await HeartbeatCoreService.overdue(
            db, now, started_at=_SERVER_STARTED
        )
    for check_id in overdue:
        try:
            async with worker_session() as db:
                if await HeartbeatCoreService.record_missed(db, check_id, now):
                    counts["missed"] += 1
        except Exception:
            counts["failed"] += 1
            logger.exception(
                "A missed heartbeat could not be stored",
                extra={"check_id": str(check_id)},
            )
    async with worker_session() as db:
        down = await HeartbeatCRUD.down(db)
    for check_id in down:
        try:
            async with worker_session() as db:
                await AlertDecisionCoreService.judge_again(db, check_id)
        except Exception:
            counts["failed"] += 1
            logger.exception(
                "The alerts of a heartbeat that is down could not be judged",
                extra={"check_id": str(check_id)},
            )
    return counts
