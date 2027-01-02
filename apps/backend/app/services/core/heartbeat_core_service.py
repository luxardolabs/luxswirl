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
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import server_start
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    CheckNotFoundException,
    HeartbeatBusyException,
    ValidationException,
)
from app.core.heartbeat_call import HeartbeatCall
from app.core.heartbeat_token import (
    heartbeat_digest,
    is_heartbeat_token,
    new_heartbeat_token,
)
from app.core.heartbeat_words import (
    allowed_text,
    broken_rule,
    failed_text,
    missed_text,
    unfinished_text,
    unusual_text,
)
from app.core.missed_call import missed_call_metrics
from app.core.rate_limit import may_keep_ping_note, may_keep_ping_output
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.db import worker_session
from app.models.check_model import Check
from app.models.enum_model import CheckType, HeartbeatCallKind, HeartbeatRunState
from app.models.heartbeat_model import HEARTBEAT_TARGET, Heartbeat
from app.schemas.check_schema import CheckUpdate
from app.schemas.heartbeat_schema import (
    MAX_PERIOD_SECONDS,
    HeartbeatCreate,
    HeartbeatSchedule,
    HeartbeatUpdate,
)
from app.services.core._heartbeat_due import (
    ONE_OF_THEM,
    after_a_miss,
    deadline,
    require_schedule,
    require_when,
    runs_every,
    schedule_of,
)
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.alert_evaluation_core_service import (
    SILENCE_TRIGGER_TYPES,
    AlertEvaluationCoreService,
)
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import CheckDependencyCoreService
from app.services.core.heartbeat_activity_core_service import (
    HeartbeatActivityCoreService,
    run_metrics,
)
from app.services.core.metrics_collector_core_service import (
    MetricsCollectorCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.heartbeat")

# What of a heartbeat's own settings is about its calls and runs.
_CALL_SETTINGS = (
    "max_run_seconds",
    "tell_unusual_runs",
    "must_contain",
    "must_not_contain",
)


def _stored(schedule: HeartbeatSchedule | None) -> dict[str, Any] | None:
    """A schedule as its column holds it."""
    return None if schedule is None else schedule.model_dump(mode="json")


class HeartbeatCoreService:
    """Makes heartbeats, and records their calls and missed deadlines."""

    @staticmethod
    def period(check: Check) -> int:
        """How often the job runs, in seconds."""
        return runs_every(check)

    @staticmethod
    def _interval_of(schedule: HeartbeatSchedule, now: datetime) -> int:
        """The longest the next runs of a new schedule are apart, in seconds, and no
        longer than a period may be (raises as `require_schedule` does)."""
        apart = require_schedule(schedule, now).longest_gap(now)
        if apart is None:
            return MAX_PERIOD_SECONDS
        return min(int(apart.total_seconds()), MAX_PERIOD_SECONDS)

    @staticmethod
    @spanned()
    async def create(db: AsyncSession, data: HeartbeatCreate) -> tuple[Check, str]:
        """A new heartbeat and its token. Its first call is waited for from now.

        Raises:
            CheckNameTakenException: Another heartbeat has its name.
            ValidationException: Its schedule is refused (`require_schedule`), it has no
                period or schedule, or both, or it may not depend on the check it names.
            CheckBusyException: Another write holds that check, or changes chains.
        """
        now = utc_now()
        require_when(data, now)
        parent_id = data.depends_on_check_id
        if parent_id is not None:
            # The parent first, as `CheckCoreService.create_check` holds it.
            await CheckDependencyCoreService.hold(db, {parent_id})
            if not await CheckCRUD.hold_existing(db, [parent_id]):
                raise ValidationException(f"Parent check {parent_id} not found")
        token = new_heartbeat_token()
        interval = (
            HeartbeatCoreService._interval_of(data.schedule, now)
            if data.schedule
            else data.period_seconds
        )
        check = await CheckCRUD.add_check(
            db,
            Check(
                agent_id=await AgentCRUD.get_or_create_server_agent(db),
                display_name=data.display_name,
                check_type=CheckType.HEARTBEAT,
                target=HEARTBEAT_TARGET,
                description=data.description,
                interval_seconds=interval,
                tags=data.tags,
                enabled=data.enabled,
            ),
        )
        heartbeat = Heartbeat(
            check_id=check.id,
            check=check,
            token_hash=heartbeat_digest(token),
            token=token,
            grace_seconds=data.grace_seconds,
            schedule=_stored(data.schedule),
            waiting_since=now,
            **{name: getattr(data, name) for name in _CALL_SETTINGS},
        )
        heartbeat.due_at = deadline(heartbeat, now)
        await HeartbeatCRUD.save(db, heartbeat)
        if parent_id is not None:
            await CheckDependencyCoreService.link(db, check, parent_id)
        return check, token

    @staticmethod
    @spanned(ids=("check_id",))
    async def update(db: AsyncSession, check_id: UUID, data: HeartbeatUpdate) -> None:
        """Change what `data` sends. A period or grace that differs dates the next
        deadline from what the wait counts from, never sooner than a whole grace from now, so
        the change itself never brings the check down, nor, while it is down, than
        a period from now, so it adds no missed one. One it enables is waited for
        afresh. A new schedule is waited for from its next time after now, and so is
        one that is down; a new grace of one that is up counts for the time it waits for,
        whose deadline is always that time and the grace.

        Raises:
            CheckNotFoundException: No heartbeat has this id.
            CheckNameTakenException: Another heartbeat has the name.
            CheckBusyException: Another write holds it, or the check it is to depend on.
            ValidationException: Its new schedule is refused (`require_schedule`), it
                would have no period or schedule, or both, or it may not depend on the
                check it names.
        """
        if data.period_seconds and data.schedule:
            raise ValidationException(ONE_OF_THEM)
        sent = data.model_dump(exclude_unset=True)
        of_calls = {name: sent.pop(name) for name in _CALL_SETTINGS if name in sent}
        grace = sent.pop("grace_seconds", None)
        period = sent.pop("period_seconds", None)
        sent.pop("schedule", None)
        check, heartbeat = await HeartbeatCoreService._held_to_write(
            db, check_id, data.depends_on_check_id
        )
        if of_calls:
            await HeartbeatCoreService._set_call_settings(db, heartbeat, of_calls)
        was_enabled = check.enabled
        if sent:
            check = await CheckCoreService.update_check(
                db, check_id, CheckUpdate(**sent), guarded=False
            )
        now = utc_now()
        before = (runs_every(check), heartbeat.grace_seconds, heartbeat.schedule)
        ends = "schedule" in data.model_fields_set and data.schedule is None
        if ends and heartbeat.schedule and not period:
            raise ValidationException("Send period_seconds to end its schedule")
        schedule = None if period else _stored(data.schedule) or heartbeat.schedule
        rescheduled = schedule != heartbeat.schedule
        if data.schedule and rescheduled:
            period = HeartbeatCoreService._interval_of(data.schedule, now)
        period, grace = period or runs_every(check), grace or heartbeat.grace_seconds
        if (period, grace, schedule) == before:
            return
        since = heartbeat.waiting_since
        if check.enabled and not was_enabled:
            since = now
        down = heartbeat.last_success is False
        if schedule and rescheduled:
            heartbeat.waiting_since = now
        if schedule and (rescheduled or down):
            since = now
        check.interval_seconds, heartbeat.grace_seconds = period, grace
        heartbeat.schedule = schedule
        await CheckCRUD.save_check(db, check)
        await HeartbeatCRUD.save(db, heartbeat)
        due = deadline(heartbeat, since)
        if schedule is None:
            due = max(due, now + timedelta(seconds=period if down else grace))
        await HeartbeatCRUD.move_deadline(db, check_id, due)

    @staticmethod
    @spanned()
    async def _set_call_settings(
        db: AsyncSession, heartbeat: Heartbeat, changes: dict[str, Any]
    ) -> None:
        """Change what its calls and runs are held to. A run going on is held to a new
        limit too, but never past it sooner than a whole grace from now."""
        for name, value in changes.items():
            setattr(heartbeat, name, value)
        await HeartbeatCRUD.save(db, heartbeat)
        if "max_run_seconds" in changes:
            limit = heartbeat.max_run_seconds
            await HeartbeatActivityCRUD.hold_to_limit(
                db,
                heartbeat.check_id,
                timedelta(seconds=limit) if limit else None,
                not_before=utc_now() + timedelta(seconds=heartbeat.grace_seconds),
            )

    @staticmethod
    @spanned(ids=("check_id",))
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
    @spanned(ids=("check_id",))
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
    @spanned()
    async def is_address(db: AsyncSession, token: str) -> bool:
        """Whether `token` is in the address of a heartbeat."""
        return (
            is_heartbeat_token(token)
            and await HeartbeatCRUD.check_id_of(db, heartbeat_digest(token)) is not None
        )

    @staticmethod
    @spanned()
    async def record_call(db: AsyncSession, token: str, call: HeartbeatCall) -> bool:
        """Take the call of the heartbeat whose address holds `token`; whether it is
        one's (see `take_call`)."""
        heartbeat = await HeartbeatCRUD.of_digest(db, heartbeat_digest(token))
        return heartbeat is not None and await HeartbeatCoreService.take_call(
            db, heartbeat, call
        )

    @staticmethod
    @spanned()
    async def take_call(
        db: AsyncSession, heartbeat: Heartbeat, call: HeartbeatCall
    ) -> bool:
        """Record a job's call, by whichever address it came; False when the heartbeat
        was deleted meanwhile. A start and a note change no state. A good end is a
        failure all the same when its text breaks a keyword rule, or, where that is
        told, when its run is unlike the others. A disabled heartbeat takes the call
        and stores no result.

        Raises:
            HeartbeatBusyException: See `_hold`; the call was not taken.
        """
        check_id = heartbeat.check_id
        held = await HeartbeatCoreService._hold(db, check_id)
        if held is None:
            return False
        check, heartbeat = held
        now = utc_now()
        failure = None
        run = None
        judged = None
        if call.kind is HeartbeatCallKind.START:
            await HeartbeatActivityCoreService.start_run(
                db, heartbeat, call.run_id, now
            )
        elif call.ends_a_run:
            broken = None
            has_rules = heartbeat.must_contain or heartbeat.must_not_contain
            if has_rules and not call.failed:
                judged = call.read_text()
                broken = broken_rule(
                    judged,
                    heartbeat.must_contain or (),
                    heartbeat.must_not_contain or (),
                    whole=call.text_whole,
                )
            run = await HeartbeatActivityCoreService.end_run(
                db, heartbeat, call, now, failed=call.failed or broken is not None
            )
            if call.failed:
                failure = failed_text(
                    call.exit_status, run.run_seconds if run else None
                )
            elif broken is not None:
                failure = broken
            elif run and run.unlike_usual is not None and heartbeat.tell_unusual_runs:
                failure = unusual_text(run.run_seconds, run.unlike_usual)
        # Past what is stored the call counts, and is told of, without its text. A
        # failure has a budget of its own, which good runs and notes never spend.
        may_keep = may_keep_ping_output if failure else may_keep_ping_note
        text = None
        sent_text = call.says_something
        if sent_text and may_keep(heartbeat.token_hash):
            text = judged or call.read_text()
            sent_text = text is not None
        await HeartbeatActivityCoreService.keep_call(
            db, check_id, call, now, failure=failure, text=text, sent_text=sent_text
        )
        if not call.ends_a_run:
            return True
        await HeartbeatCRUD.move_deadline(db, check_id, deadline(heartbeat, now), now)
        if check.enabled:
            await HeartbeatCoreService._store(
                db,
                check,
                now,
                error=failure,
                output=text if failure else None,
                metrics=run_metrics(run.run_seconds) if run else None,
            )
        return True

    @staticmethod
    @spanned()
    async def overdue(
        db: AsyncSession, now: datetime, *, started_at: datetime
    ) -> list[UUID]:
        """The enabled heartbeats whose call has not come in time."""
        return await HeartbeatCRUD.overdue(db, now, started_at=started_at)

    @staticmethod
    @spanned(ids=("check_id",))
    async def record_missed(db: AsyncSession, check_id: UUID, now: datetime) -> bool:
        """Store that a heartbeat's call did not come, unless it came meanwhile."""
        held = await HeartbeatCoreService._hold(db, check_id)
        if held is None:
            return False
        check, heartbeat = held
        if heartbeat.due_at >= now or not check.enabled:
            return False
        if await HeartbeatActivityCRUD.waits_for_a_run(db, check_id, now):
            return False
        waited = (
            (now - heartbeat.last_call_at).total_seconds()
            if heartbeat.last_call_at
            else None
        )
        schedule = schedule_of(heartbeat)
        was_due = heartbeat.due_at - timedelta(seconds=heartbeat.grace_seconds)
        expected = (
            f"every {allowed_text(HeartbeatCoreService.period(check))}"
            if schedule is None
            else f"at {schedule.shown(was_due)}"
        )
        going_on = await HeartbeatActivityCRUD.newest_going_on(db, [check_id])
        run = going_on.get(check_id)
        # When it was due tells a missed call from any other failure, and lets a check
        # above hold it. A job that began was not kept from it by its host.
        metrics: str | None = missed_call_metrics(was_due)
        if run is None or run.started_at < heartbeat.waiting_since:
            error = missed_text(
                waited,
                expected,
                says_starts=await HeartbeatActivityCRUD.has_runs(db, check_id),
            )
        elif run.started_at < server_start.STARTED_AT:
            # Its end, or the next start, may have come while the server was down.
            error = missed_text(waited, expected, says_starts=False)
        else:
            error, metrics = unfinished_text(run.started_at, now, None), None
        await HeartbeatCRUD.move_deadline(db, check_id, after_a_miss(heartbeat, now))
        await HeartbeatCoreService._store(db, check, now, error=error, metrics=metrics)
        return True

    @staticmethod
    @spanned(ids=("check_id", "run_id"))
    async def record_overrun(
        db: AsyncSession, run_id: UUID, check_id: UUID, now: datetime
    ) -> bool:
        """Store that a run is past its limit, once, unless it ended meanwhile. Its
        call, when that is overdue too, is not missed besides."""
        held = await HeartbeatCoreService._hold(db, check_id)
        if held is None:
            return False
        check, heartbeat = held
        run = await HeartbeatActivityCRUD.get_run(db, run_id)
        if (
            run is None
            or run.state is not HeartbeatRunState.RUNNING
            or run.overran_at is not None
            or run.ends_by is None
            or run.ends_by >= now
            or not check.enabled
        ):
            return False
        run.overran_at = now
        await HeartbeatActivityCRUD.save_run(db, run)
        if heartbeat.due_at < now:
            await HeartbeatCRUD.move_deadline(
                db, check_id, after_a_miss(heartbeat, now)
            )
        limit = (run.ends_by - run.started_at).total_seconds()
        await HeartbeatCoreService._store(
            db, check, now, error=unfinished_text(run.started_at, now, limit)
        )
        return True

    @staticmethod
    @spanned(ids=("check_id",))
    async def _hold(db: AsyncSession, check_id: UUID) -> tuple[Check, Heartbeat] | None:
        """The check and its heartbeat, held in the order a delete takes them.

        Raises:
            HeartbeatBusyException: Another write is deleting the check.
        """
        try:
            held = await CheckCRUD.hold_existing(db, [check_id])
        except CheckBusyException as exc:
            record_exception_in_span(exc)
            raise HeartbeatBusyException() from None
        if not held:
            return None
        heartbeat = await HeartbeatCRUD.lock(db, check_id)
        check = await CheckCRUD.get_by_id(db, check_id)
        if heartbeat is None or check is None:
            return None
        return check, heartbeat

    @staticmethod
    @spanned()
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
            except Exception as exc:
                record_exception_in_span(exc)
                logger.exception("Error updating Prometheus metrics")
        await AlertDecisionCoreService.queue_report_results(
            db, [(result.check_id, result.timestamp) for result in stored]
        )


async def check_heartbeats() -> dict[str, int]:
    """Scheduler job: store each run that is past its limit and each call that did
    not come, then judge the alerts of each heartbeat that is down again, each in its
    own transaction, so one that fails keeps none of the others from being told."""
    now = utc_now()
    counts = {"missed": 0, "overran": 0, "failed": 0}
    async with worker_session() as db:
        overrun = await HeartbeatActivityCRUD.overrun(
            db, now, started_at=server_start.STARTED_AT
        )
    # First, so one whose call is overdue as well is told of as a run that hangs.
    for run_id, check_id in overrun:
        try:
            async with worker_session() as db:
                if await HeartbeatCoreService.record_overrun(db, run_id, check_id, now):
                    counts["overran"] += 1
        except Exception:
            counts["failed"] += 1
            logger.exception(
                "A run past its limit could not be stored",
                extra={"check_id": str(check_id)},
            )
    async with worker_session() as db:
        overdue = await HeartbeatCoreService.overdue(
            db, now, started_at=server_start.STARTED_AT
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
