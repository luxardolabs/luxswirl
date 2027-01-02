"""
Platform watch - opens and ends the problems of LuxSwirl's own, and has the
platform_health alerts tell of them.

The scheduler runs `watch_platform` every minute. One pass:

1. `observe` writes what `PlatformHealthCoreService` reads into `platform_problems`. A
   problem is opened once it has lasted as long as its kind must, and is over once it
   has been gone as long as its kind must (`_GONE_FOR`), so a figure that hovers is one
   problem and not ten.
2. Each enabled platform_health alert is decided: one notification when a problem it
   watches opens, one when it is over, and the alert's own reminders between, by the
   same rules as an outage (`AlertTellingCoreService`): a start that reached nobody is
   told again while the problem lasts, and its end is told only to who heard of it.
3. What an editor accepted on the Alerting page and is no longer so is forgotten.
4. The same alerts tell once of what a heartbeat group's key made
   (`HeartbeatGroupNewsCoreService`), which is news and no problem.

A provider that fails is told through the alert's other providers. With no other, nobody
can be told while it lasts: the Alerting page shows it, the alive call stops, and once it
works again its end is told all the same, with what it did not deliver.

A snoozed problem, and one of an agent a maintenance window covers, is told of once the
snooze or the window is over, if it still goes on; the end of one told before waits too.
Nothing is written meanwhile, so there is nothing to take back.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import (
    PLATFORM_END_TOLD_WITHIN,
    PLATFORM_OVER,
    PLATFORM_PROBLEM,
    PROVIDER_WORKS_AGAIN,
    RECOVERY_NOT_ANNOUNCED,
)
from app.core.datetime_utils import utc_now
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.crud.platform_problem_crud import PlatformProblemCRUD
from app.db import worker_session
from app.models.alert_model import Alert
from app.models.enum_model import (
    AlertNews,
    AlertTriggerType,
    NotificationStatus,
    PlatformProblemKind,
)
from app.models.notification_log_model import NotificationLog
from app.models.platform_problem_model import PlatformProblem
from app.notifications.providers.base import NotificationContext
from app.schemas.alert_schema import SendDecision
from app.schemas.alert_trigger_config_schema import platform_conditions
from app.schemas.maintenance_cover_schema import Cover
from app.schemas.platform_health_schema import (
    AGENT_KINDS,
    Finding,
    PlatformNotice,
    PlatformWatchCounts,
)
from app.services.core.alert_resend_core_service import AlertResendCoreService
from app.services.core.alert_telling_core_service import AlertTellingCoreService
from app.services.core.alerting_choice_core_service import AlertingChoiceCoreService
from app.services.core.heartbeat_group_news_core_service import (
    HeartbeatGroupNewsCoreService,
)
from app.services.core.maintenance_cover_core_service import (
    MaintenanceCoverCoreService,
)
from app.services.core.notification_core_service import NotificationCoreService
from app.services.core.platform_health_core_service import PlatformHealthCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.platform_watch")

# How long a problem is gone before it is over, so one that comes and goes is one; the
# others are over at once. A provider or a job that fails every few runs works between.
_GONE_FOR = {
    PlatformProblemKind.AGENT_NEAR_LIMIT: timedelta(minutes=10),
    PlatformProblemKind.AGENT_BACKLOG: timedelta(minutes=5),
    PlatformProblemKind.AGENT_LOSING_RESULTS: timedelta(minutes=30),
    PlatformProblemKind.PROVIDER_FAILING: timedelta(minutes=30),
    PlatformProblemKind.JOB_FAILING: timedelta(minutes=30),
    PlatformProblemKind.ALERTING_STUCK: timedelta(minutes=5),
}
# The most problems over that one pass reads.
_ENDS_READ = 500
# A provider's end is told by an alert that never told its start only this soon after it
# is known, so an alert made later does not tell of old ones.
_UNTOLD_END_WITHIN = _GONE_FOR[PlatformProblemKind.PROVIDER_FAILING] + timedelta(
    minutes=10
)
# How long a problem that is over is kept, for `what_happened` and the page.
KEPT_FOR = timedelta(days=90)

# Why the end of a problem whose subject is gone is recorded and not sent.
_NO_LONGER_WATCHED = "Switched off or deleted; no longer watched"

_FRESH = SendDecision(send=True)


def lasted(began_at: datetime, until: datetime) -> str:
    """How long a problem lasted, in words."""
    minutes = max(int((until - began_at).total_seconds() // 60), 0)
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min"
    return f"{hours // 24} days"


class PlatformWatchCoreService:
    """Keeps the problems of LuxSwirl's own, and tells of them."""

    # ── What is wrong ────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def observe(db: AsyncSession, now: datetime) -> PlatformWatchCounts:
        """Write what is wrong now: begin, open, and end problems."""
        counts = PlatformWatchCounts()
        findings = {
            finding.key: finding
            for finding in await PlatformHealthCoreService.findings(db, now)
        }
        for problem in await PlatformProblemCRUD.going_on(db):
            if problem.kind is None:
                # Another release's: only it knows when that is over.
                continue
            finding = findings.pop((problem.kind, problem.subject_key), None)
            if await PlatformWatchCoreService._goes_on(db, problem, finding, now):
                counts.going_on += problem.opened_at is not None
                counts.opened += problem.opened_at == now
            else:
                counts.ended += problem.opened_at is not None
        for finding in findings.values():
            if finding.in_between or await PlatformWatchCoreService._is_old_news(
                db, finding
            ):
                continue
            opens = not finding.lasting
            await PlatformProblemCRUD.add(
                db,
                PlatformProblem(
                    kind=finding.kind,
                    subject_key=finding.subject_key,
                    subject_id=finding.subject_id,
                    subject_name=finding.subject_name[:255],
                    detail=finding.detail,
                    marker=finding.marker,
                    began_at=finding.since or now,
                    opened_at=now if opens else None,
                ),
            )
            counts.going_on += opens
            counts.opened += opens
        await PlatformProblemCRUD.save(db)
        await PlatformProblemCRUD.delete_over_before(db, now - KEPT_FOR)
        return counts

    @staticmethod
    @spanned()
    async def _is_old_news(db: AsyncSession, finding: Finding) -> bool:
        """Whether nothing has got worse since the last problem of this kind of the
        subject's was over: its agent was away for a while, and shows the same again."""
        if finding.latest is None:
            return False
        ended_at = await PlatformProblemCRUD.last_ended_at(
            db, finding.kind, finding.subject_key
        )
        return ended_at is not None and finding.latest <= ended_at

    @staticmethod
    @spanned()
    async def _goes_on(
        db: AsyncSession,
        problem: PlatformProblem,
        finding: Finding | None,
        now: datetime,
    ) -> bool:
        """Bring one problem up to what was found of it; False once it is over."""
        moved = finding is not None and finding.moved_on_from(problem.marker)
        if finding is not None:
            problem.marker = finding.marker
        if problem.opened_at is None:
            if finding is None or finding.in_between:
                await PlatformProblemCRUD.forget(db, problem)
                return False
            problem.detail = finding.detail
            if moved:
                problem.began_at = now
            elif now - problem.began_at >= finding.lasting:
                problem.opened_at = now
            return True
        if finding is not None and not moved:
            if not finding.in_between:
                problem.detail = finding.detail
            problem.subject_name = finding.subject_name[:255]
            problem.clear_since = None
            return True
        problem.clear_since = problem.clear_since or now
        kind = problem.kind
        gone_for = _GONE_FOR.get(kind, timedelta()) if kind else timedelta()
        if now - problem.clear_since < gone_for:
            return True
        problem.ended_at = problem.clear_since
        problem.is_withdrawn = not await PlatformProblemCRUD.is_watched(
            db, kind, problem.subject_key
        )
        return False

    # ── Who is told ──────────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def decide(
        db: AsyncSession, now: datetime, counts: PlatformWatchCounts
    ) -> list[PlatformNotice]:
        """What each enabled platform_health alert has to tell. One that fails is
        logged, and the others still tell."""
        alerts = await AlertCRUD.list_enabled_alerts_by_trigger(
            db, (AlertTriggerType.PLATFORM_HEALTH,)
        )
        if not alerts:
            return []
        going_on = [
            problem
            for problem in await PlatformProblemCRUD.going_on(db)
            if problem.opened_at is not None
        ]
        over = await PlatformProblemCRUD.ended_since(
            db, now - PLATFORM_END_TOLD_WITHIN, limit=_ENDS_READ
        )
        problems = [*over, *going_on]
        agent_ids = {
            problem.subject_id
            for problem in problems
            if problem.subject_id and problem.kind in AGENT_KINDS
        }
        cover = (
            await MaintenanceCoverCoreService.cover(db, [now], (), agent_ids)
            if agent_ids
            else Cover()
        )
        free = [
            problem
            for problem in problems
            if not PlatformWatchCoreService._held(problem, cover, now, counts)
        ]
        await PlatformProblemCRUD.save(db)
        notices: list[PlatformNotice] = []
        for alert in alerts:
            try:
                async with db.begin_nested():
                    notices += await PlatformWatchCoreService._decide_alert(
                        db, alert, free, now
                    )
            except Exception as exc:
                record_exception_in_span(exc)
                counts.failed += 1
                logger.exception(
                    "Platform alert not decided", extra={"alert_id": str(alert.id)}
                )
        return notices

    @staticmethod
    def _held(
        problem: PlatformProblem,
        cover: Cover,
        now: datetime,
        counts: PlatformWatchCounts,
    ) -> bool:
        """Whether nobody is told anything of a problem now: it is snoozed, or its
        agent is in a maintenance window, whose name the problem keeps."""
        if problem.snoozed_until is not None and problem.snoozed_until > now:
            counts.held += problem.ended_at is None
            return True
        if problem.subject_id is None or problem.kind not in AGENT_KINDS:
            return False
        window = cover.holds_agent(problem.subject_id, now)
        if window is None:
            if problem.ended_at is None:
                problem.held_by = None
            return False
        if problem.ended_at is None:
            problem.held_by = window.name
            counts.held += 1
        return True

    @staticmethod
    @spanned()
    async def _decide_alert(
        db: AsyncSession,
        alert: Alert,
        problems: Collection[PlatformProblem],
        now: datetime,
    ) -> list[PlatformNotice]:
        watched = platform_conditions(alert.trigger_config)
        mappings = await AlertCRUD.list_active_notif_mappings_for_alert(db, alert.id)
        providers = tuple(mapping.notification_provider.id for mapping in mappings)
        if not providers:
            return []
        mine = [problem for problem in problems if problem.kind in watched]
        last = await PlatformProblemCRUD.last_words(
            db, alert.id, [problem.id for problem in mine]
        )
        notices = []
        for problem in mine:
            notice = await (
                PlatformWatchCoreService._start_of(
                    db, alert, problem, last.get(problem.id), providers
                )
                if problem.ended_at is None
                else PlatformWatchCoreService._end_of(
                    db, alert, problem, last.get(problem.id), providers, now
                )
            )
            if notice is not None:
                notices.append(notice)
        return notices

    @staticmethod
    @spanned()
    async def _start_of(
        db: AsyncSession,
        alert: Alert,
        problem: PlatformProblem,
        last: NotificationLog | None,
        providers: tuple[UUID, ...],
    ) -> PlatformNotice | None:
        """What the alert says of a problem that goes on: that it began, or its
        reminder."""
        # Never through the one that fails.
        failing = (
            problem.subject_id
            if problem.kind == PlatformProblemKind.PROVIDER_FAILING
            else None
        )
        providers = tuple(each for each in providers if each != failing)
        if not providers:
            return None
        decision = (
            _FRESH
            if last is None
            else await AlertResendCoreService.decide(db, alert, last, leave_out=failing)
        )
        through = tuple(decision.among(providers))
        if not decision.send or not through:
            return None
        return PlatformWatchCoreService._notice(
            alert,
            problem,
            PLATFORM_PROBLEM,
            decision,
            through,
            problem.detail,
        )

    @staticmethod
    @spanned()
    async def _end_of(
        db: AsyncSession,
        alert: Alert,
        problem: PlatformProblem,
        last: NotificationLog | None,
        providers: tuple[UUID, ...],
        now: datetime,
    ) -> PlatformNotice | None:
        """What the alert says of a problem that is over, once. Of one whose subject
        was switched off or deleted, nothing: nobody made it well."""
        if problem.is_withdrawn and last is None:
            return None
        ended_at = problem.ended_at or now
        detail = f"Over after {lasted(problem.began_at, ended_at)}. {problem.detail}"
        is_provider = problem.kind == PlatformProblemKind.PROVIDER_FAILING
        if last is None:
            # A snooze holds it, and may have ended since.
            known_at = max(ended_at, problem.snoozed_until or ended_at)
            if not is_provider or now - known_at > _UNTOLD_END_WITHIN:
                return None
            tells = alert.notify_on_recovery
        elif last.notification_hash != PLATFORM_PROBLEM:
            return None
        else:
            tells = alert.notify_on_recovery and (
                is_provider or await AlertTellingCoreService.was_told(db, alert, last)
            )
        if not tells and last is None:
            return None
        unsent = None if tells else RECOVERY_NOT_ANNOUNCED
        if problem.is_withdrawn:
            unsent = _NO_LONGER_WATCHED
        elif last is not None and not is_provider:
            # One put on the alert since never heard that it began.
            heard = await PlatformProblemCRUD.told_through(db, alert.id, problem.id)
            providers = tuple(each for each in providers if each in heard)
            if not providers:
                return None
        return PlatformWatchCoreService._notice(
            alert,
            problem,
            PROVIDER_WORKS_AGAIN if is_provider else PLATFORM_OVER,
            _FRESH,
            providers,
            detail,
            unsent=unsent,
        )

    @staticmethod
    def _notice(
        alert: Alert,
        problem: PlatformProblem,
        state_key: str,
        decision: SendDecision,
        providers: tuple[UUID, ...],
        detail: str,
        *,
        unsent: str | None = None,
    ) -> PlatformNotice:
        over = state_key != PLATFORM_PROBLEM
        agent_id = problem.subject_id if problem.kind in AGENT_KINDS else None
        return PlatformNotice(
            alert_id=alert.id,
            problem_id=problem.id,
            agent_id=agent_id,
            state_key=state_key,
            decision=decision,
            provider_ids=providers,
            unsent=unsent,
            context=NotificationContext(
                check_name=problem.subject_name,
                check_type="platform",
                # It connects to nothing: there is no address to show, or to mask.
                target="",
                agent_id=agent_id,
                status="success" if over else "problem",
                news=AlertNews.PROBLEM_OVER if over else AlertNews.PROBLEM,
                success=over,
                timestamp=utc_now().isoformat(),
                detail=detail,
                alert_name=alert.name,
                alert_description=alert.description,
                is_recovery=over,
                custom_subject=alert.custom_subject,
                custom_message=alert.custom_message,
            ),
        )

    @staticmethod
    @spanned()
    async def record(
        db: AsyncSession, notice: PlatformNotice, counts: PlatformWatchCounts
    ) -> None:
        """Queue one decided notification, or record an end nobody is told of."""
        if notice.unsent:
            await AlertCRUD.add_notification_logs(
                db,
                [
                    NotificationLog(
                        alert_id=notice.alert_id,
                        notification_provider_id=provider_id,
                        agent_id=notice.agent_id,
                        platform_problem_id=notice.problem_id,
                        check_success=True,
                        status=NotificationStatus.SUPPRESSED,
                        error_message=notice.unsent,
                        notification_hash=notice.state_key,
                        sent_at=utc_now(),
                    )
                    for provider_id in notice.provider_ids
                ],
            )
            return
        decision = await AlertResendCoreService.with_room(
            db, notice.alert_id, notice.decision
        )
        if not decision.send:
            return
        await NotificationLogCRUD.ask_put_off_again(
            db, notice.alert_id, None, notice.agent_id, notice.problem_id
        )
        await NotificationCoreService.queue_notifications(
            db,
            decision.among(notice.provider_ids),
            notice.context,
            alert_id=notice.alert_id,
            check_result_id=None,
            check_result_timestamp=None,
            agent_id=notice.agent_id,
            platform_problem_id=notice.problem_id,
            notification_hash=notice.state_key,
            told=decision.told,
        )
        if notice.state_key == PLATFORM_PROBLEM:
            counts.notified += 1
        else:
            counts.recovered += 1
        logger.info(
            "Platform alert notified",
            extra={
                "alert_id": str(notice.alert_id),
                "platform_problem_id": str(notice.problem_id),
                "state": notice.state_key,
                "is_resend": decision.is_resend,
            },
        )


async def watch_platform() -> dict[str, int]:
    """Scheduler job: what is wrong in one transaction, what each alert has to tell in
    another, then each notification in its own, so a pass cut short keeps what it did."""
    now = utc_now()
    async with worker_session() as db:
        counts = await PlatformWatchCoreService.observe(db, now)
    async with worker_session() as db:
        notices = await PlatformWatchCoreService.decide(db, now, counts)
    for notice in notices:
        async with worker_session() as db:
            await PlatformWatchCoreService.record(db, notice, counts)
    async with worker_session() as db:
        await AlertingChoiceCoreService.settle(db)
    # swallowed-exceptions: news of a new heartbeat, told at the next pass; no reason to
    # call this job failed, which stops the alive call.
    try:
        async with worker_session() as db:
            await HeartbeatGroupNewsCoreService.tell(db, now)
    except Exception:
        logger.exception("The heartbeats that groups' keys made could not be told of")
    return counts.as_dict()
