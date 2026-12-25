"""
Heartbeats - checks no agent runs: a job calls an address of its own when it ends.

A call is stored as an ordinary result of the check, and so is the call that
never came, so alerts, recoveries, history, uptime and status pages read a
heartbeat as they read any check. The results are owned by the built-in agent
row (`AgentCRUD.get_or_create_server_agent`).

The pass that notices a missed call runs every minute. While a job stays silent
it stores one failure a period, so the check's current result never goes stale.
"""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.heartbeat_token import (
    heartbeat_digest,
    is_heartbeat_token,
    new_heartbeat_token,
)
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.db import worker_session
from app.models.check_model import Check
from app.models.enum_model import CheckType
from app.models.heartbeat_model import Heartbeat
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.heartbeat")

# What the check's required target holds: a heartbeat connects to nothing.
HEARTBEAT_TARGET = "heartbeat"
_DAY = 86_400
FAILED_RUN = "The job reported a failed run"

# When this server process began: before it, no job's call could reach it.
_SERVER_STARTED = utc_now()


def _span(seconds: float) -> str:
    """A length of time as a person says it, in its largest whole unit."""
    minutes = max(1, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 72 else f"{hours // 24} days"


class HeartbeatCoreService:
    """Makes heartbeats, and records their calls and missed deadlines."""

    @staticmethod
    async def create(
        db: AsyncSession, *, display_name: str, period_seconds: int, grace_seconds: int
    ) -> tuple[Check, str]:
        """A new heartbeat and its token. Its first call is waited for from now."""
        token = new_heartbeat_token()
        check = await CheckCRUD.add_check(
            db,
            Check(
                agent_id=await AgentCRUD.get_or_create_server_agent(db),
                display_name=display_name,
                check_type=CheckType.HEARTBEAT,
                target=HEARTBEAT_TARGET,
                interval_seconds=period_seconds,
            ),
        )
        await HeartbeatCRUD.add(
            db,
            Heartbeat(
                check_id=check.id,
                token_hash=heartbeat_digest(token),
                token=token,
                grace_seconds=grace_seconds,
                due_at=utc_now() + timedelta(seconds=period_seconds + grace_seconds),
            ),
        )
        return check, token

    @staticmethod
    async def is_address(db: AsyncSession, token: str) -> bool:
        """Whether `token` is in the address of a heartbeat."""
        return (
            is_heartbeat_token(token)
            and await HeartbeatCRUD.check_id_of(db, heartbeat_digest(token)) is not None
        )

    @staticmethod
    async def record_call(db: AsyncSession, token: str, *, failed: bool) -> bool:
        """Record the job's call; whether the token is a heartbeat's address. A
        disabled one takes the call and stores no result."""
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
                db, check, now, error=FAILED_RUN if failed else None
            )
        return True

    @staticmethod
    async def overdue(
        db: AsyncSession, now: datetime, *, started_at: datetime
    ) -> list[UUID]:
        """The enabled heartbeats whose call has not come in time."""
        await HeartbeatCRUD.excuse_disabled(db, now)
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
        period = check.interval_seconds or _DAY
        since = (
            f"for {_span((now - heartbeat.last_call_at).total_seconds())}"
            if heartbeat.last_call_at
            else "since it was made"
        )
        await HeartbeatCRUD.move_deadline(db, check_id, now + timedelta(seconds=period))
        await HeartbeatCoreService._store(
            db, check, now, error=f"No call {since}, expected every {_span(period)}"
        )
        return True

    @staticmethod
    async def _hold(db: AsyncSession, check_id: UUID) -> tuple[Check, Heartbeat] | None:
        """The check and its heartbeat, held in the order a delete takes them."""
        if not await CheckCRUD.key_share_existing(db, [check_id]):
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
            seconds=(check.interval_seconds or _DAY) + heartbeat.grace_seconds
        )

    @staticmethod
    async def _store(
        db: AsyncSession, check: Check, at: datetime, *, error: str | None
    ) -> None:
        """Store a result and queue it for the check's alerts, in one transaction."""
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
                }
            ],
        )
        await AlertDecisionCoreService.queue_report_results(
            db, [(result.check_id, result.timestamp) for result in stored]
        )


async def check_heartbeats() -> dict[str, int]:
    """Scheduler job: store each call that did not come, each in its own
    transaction, so one that fails keeps none of the others from being told."""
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
    return counts
