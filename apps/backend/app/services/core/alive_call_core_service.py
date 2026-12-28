"""
Alive call - tells an address outside this server that it is alive.

No alert of LuxSwirl's own can say that LuxSwirl is dead. So every few minutes it calls
an address the owner gave, a Healthchecks.io check or a heartbeat of another LuxSwirl,
and whatever listens there tells the owner when the calls stop.

A call says "I am alive and would tell you if something were wrong", so none is made
unless that is so (`why_not`): the database answered; this process's alert decision and
delivery loops ended a pass lately; the scheduler's silence and platform passes
succeeded lately; nothing waits to be judged or sent for too long; and an alert that is
on tells of an outage through a provider that works. It runs on a loop of its own
(`app/background/alive_call_worker.py`), not as a scheduler job: a dead scheduler must
stop it.

The address is a credential. It is stored encrypted, shown to nobody again but for its
host, and no error quotes it.
"""

import asyncio
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import pass_beats
from app.core.check_target_validator import validate_check_target
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException, ValidationException
from app.core.target_origin import target_origin
from app.crud.outside_watch_crud import OutsideWatchCRUD
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.db import worker_session
from app.models.enum_model import PlatformProblemKind, SchedulerExecutionStatus
from app.models.outside_watch_model import OutsideWatch
from app.models.scheduler_model import JobConfiguration
from app.notifications.config_fields import ConfigFieldError
from app.notifications.providers.base import provider_url
from app.notifications.providers.outside_call import call_outside
from app.schemas.outside_watch_schema import (
    OutsideCallResult,
    OutsideWatchState,
    OutsideWatchUpdate,
)
from app.schemas.setting_schema import NetworkProtection
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alive_call")

DEFAULT_INTERVAL_MINUTES = 5
# How long ago a loop's pass, or a job's run, still says that it works.
LATELY = timedelta(minutes=5)
# The scheduler jobs no alert would be told without, by what they are called here.
_NEEDED_JOBS = {
    "evaluate_silence_alerts": "the pass for silent checks and agents",
    "watch_platform": "the pass over LuxSwirl's own problems",
}
_LOOPS = {
    pass_beats.DECISIONS: "alerts are not being decided",
    pass_beats.DELIVERIES: "notifications are not being sent",
}


class AliveCallCoreService:
    """Sets, judges and makes the call that says the server is alive."""

    # ── The address ──────────────────────────────────────────────────────────

    @staticmethod
    def _state(watch: OutsideWatch | None) -> OutsideWatchState:
        if watch is None:
            return OutsideWatchState(configured=False)
        return OutsideWatchState(
            configured=True,
            is_enabled=watch.is_enabled,
            address=target_origin(watch.url),
            interval_minutes=watch.interval_minutes,
            last_called_at=watch.last_called_at,
            last_answered_at=watch.last_answered_at,
            last_error=watch.last_error,
            held_back=watch.held_back if watch.is_enabled else None,
        )

    @staticmethod
    async def state(db: AsyncSession) -> OutsideWatchState:
        return AliveCallCoreService._state(await OutsideWatchCRUD.get(db))

    @staticmethod
    async def configure(
        db: AsyncSession, data: OutsideWatchUpdate
    ) -> OutsideWatchState:
        """Set the address, or change what is set. The next call is made at once.

        Raises:
            ValidationException: No address is given and none is set, or the address
                is none the server can call.
        """
        url = data.url.strip() if data.url else None
        if url:
            try:
                provider_url({"url": url}, "url")
            except ConfigFieldError as e:
                raise ValidationException(str(e)) from None
            network = await SettingsCoreService.get_network_protection(db)
            await asyncio.to_thread(
                validate_check_target,
                url,
                block_cloud_metadata=True,
                block_private_networks=network.block_private_networks,
            )
        watch = await OutsideWatchCRUD.get(db, lock=True)
        if watch is None:
            if not url:
                raise ValidationException("url is needed: no address is set yet")
            watch = await OutsideWatchCRUD.add(
                db,
                OutsideWatch(
                    url=url,
                    interval_minutes=data.interval_minutes or DEFAULT_INTERVAL_MINUTES,
                    is_enabled=data.is_enabled is not False,
                ),
            )
        else:
            if url and url != watch.url:
                watch.url = url
                watch.last_answered_at = None
            if data.interval_minutes is not None:
                watch.interval_minutes = data.interval_minutes
            if data.is_enabled is not None:
                watch.is_enabled = data.is_enabled
            watch.last_called_at = watch.last_error = watch.held_back = None
            watch = await OutsideWatchCRUD.save(db, watch)
        logger.info("Outside watch set", extra={"enabled": watch.is_enabled})
        return AliveCallCoreService._state(watch)

    @staticmethod
    async def forget(db: AsyncSession) -> None:
        """Forget the address: nobody is called.

        Raises:
            NotFoundException: None is set.
        """
        if not await OutsideWatchCRUD.delete(db):
            raise NotFoundException("No outside address is set")
        logger.info("Outside watch forgotten")

    # ── Whether to call ──────────────────────────────────────────────────────

    @staticmethod
    async def why_not(db: AsyncSession, now: datetime) -> list[str]:
        """What keeps the server from saying that it would tell of an outage; nothing
        when it would."""
        reasons = [
            said
            for loop, said in _LOOPS.items()
            if (since := pass_beats.seconds_since(loop)) is None
            or since > LATELY.total_seconds()
        ]
        jobs = {job.job_key: job for job in await PlatformProblemCRUD.jobs(db)}
        reasons += [
            f"{name} did not run"
            for key, name in _NEEDED_JOBS.items()
            if not AliveCallCoreService._ran_lately(jobs.get(key), now)
        ]
        reasons += [
            f"{problem.subject_name.lower()} is stuck"
            for problem in await PlatformProblemCRUD.going_on(db)
            if problem.kind == PlatformProblemKind.ALERTING_STUCK
            and problem.opened_at is not None
        ]
        if not await PlatformHealthCoreService.an_outage_would_be_told(db):
            reasons.append(
                "no alert that is on tells of an outage through a provider that works"
            )
        return reasons

    @staticmethod
    def _ran_lately(job: JobConfiguration | None, now: datetime) -> bool:
        if job is None or not job.enabled or job.last_run_at is None:
            return False
        every = timedelta(seconds=job.interval_seconds or 60)
        return (
            job.last_status == SchedulerExecutionStatus.SUCCESS
            and now - job.last_run_at <= max(LATELY, every * 3)
        )

    # ── The call ─────────────────────────────────────────────────────────────

    @staticmethod
    async def call_when_due(now: datetime | None = None) -> bool:
        """Make the call that is due, unless something keeps the server from telling
        anybody anything; whether one was made."""
        now = now or utc_now()
        async with worker_session() as db:
            watch = await OutsideWatchCRUD.get(db)
            if watch is None or not watch.is_enabled:
                return False
            due_at = (watch.last_called_at or now) + timedelta(
                minutes=watch.interval_minutes
            )
            if watch.last_called_at is not None and now < due_at:
                return False
            reasons = await AliveCallCoreService.why_not(db, now)
            if reasons:
                said = "; ".join(reasons)[:1000]
                if said != watch.held_back:
                    logger.error("Outside watch not called", extra={"reasons": reasons})
                    await OutsideWatchCRUD.note(db, held_back=said)
                return False
            url = watch.url
            network = await SettingsCoreService.get_network_protection(db)
            if not await OutsideWatchCRUD.take_turn(db, now):
                return False
        await AliveCallCoreService._call_and_note(url, network, now)
        return True

    @staticmethod
    async def _call_and_note(
        url: str, network: NetworkProtection, called_at: datetime
    ) -> str | None:
        """Make the call noted as made at `called_at`, and record how it went: unless
        another was made since, or the address was changed, which this says nothing of."""
        error = await call_outside(url, network)
        async with worker_session() as db:
            if error is None:
                await OutsideWatchCRUD.note(
                    db,
                    called_at=called_at,
                    last_answered_at=utc_now(),
                    last_error=None,
                )
            else:
                await OutsideWatchCRUD.note(
                    db, called_at=called_at, last_error=error[:500]
                )
                logger.warning("Outside watch call failed", extra={"error": error})
        return error

    @staticmethod
    async def call_now() -> OutsideCallResult:
        """Call the address because somebody asked, whatever `why_not` says.

        Raises:
            NotFoundException: None is set.
        """
        now = utc_now()
        async with worker_session() as db:
            watch = await OutsideWatchCRUD.get(db)
            if watch is None:
                raise NotFoundException("No outside address is set")
            url = watch.url
            network = await SettingsCoreService.get_network_protection(db)
            reasons = await AliveCallCoreService.why_not(db, now)
            await OutsideWatchCRUD.note(db, last_called_at=now)
        error = await AliveCallCoreService._call_and_note(url, network, now)
        return OutsideCallResult(
            success=error is None,
            error=error,
            would_be_held_back="; ".join(reasons) or None,
        )
