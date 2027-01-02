"""
Certificate alerts - a certificate as the agents that report on a check see it.

During a rolling renewal the agents of one check can see different certificates,
each on its own edge. Each certificate near its expiry is told of once in each band,
whichever agents see it, and their end once every reporting agent sees a safe one.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import (
    CERTIFICATE_SAFE,
    CERTIFICATE_WARNED,
    PARENT_DOWN,
    told_before,
)
from app.core.certificate import (
    CertificateWarning,
    certificate_in,
    certificate_state,
    days_left,
    expiry_day,
    read_warning,
    warned_of,
)
from app.core.liveness import silent_after
from app.core.telemetry import spanned
from app.crud.alert_crud import AlertCRUD
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import AssignmentMode
from app.models.notification_log_model import NotificationLog
from app.schemas.certificate_news_schema import CertificateNews
from app.schemas.check_outage_schema import CheckView
from app.services.core.check_outage_core_service import CheckOutageCoreService

# How many of an agent's results are read back for the last certificate it saw: one
# read out of time now and then, not a check that reads none.
_LOOK_BACK = 10
# How many are read back for the certificate another took the place of: the alert may
# have been snoozed, or its agent cut off, as it did.
_LOOK_BACK_FOR_REPLACED = 200


class CertificateAlertCoreService:
    """Reads a check's certificate across the agents that run it."""

    @staticmethod
    def certificate_seen(result: CheckResult) -> bool:
        """Whether the result describes a certificate."""
        return bool(certificate_in(result.get_metrics()))

    @staticmethod
    def state(alert: Alert, result: CheckResult) -> str:
        """The alert's state for the certificate one result describes."""
        return certificate_state(
            days_left(certificate_in(result.get_metrics())), alert.trigger_config
        )

    @staticmethod
    def worst(alert: Alert, view: CheckView) -> CheckResult | None:
        """The result whose certificate expires soonest; before one outside every
        band of the alert, one whose expiry cannot be read. None when none describes
        one."""
        unreadable: CheckResult | None = None
        soonest: tuple[int | float, CheckResult] | None = None
        for result in view.results:
            if not (certificate := certificate_in(result.get_metrics())):
                continue
            days = days_left(certificate)
            if days is None:
                unreadable = unreadable or result
            elif soonest is None or days < soonest[0]:
                soonest = (days, result)
        if soonest is None:
            return unreadable
        safe = certificate_state(soonest[0], alert.trigger_config) == CERTIFICATE_SAFE
        return unreadable if safe and unreadable is not None else soonest[1]

    @staticmethod
    def all_safe(alert: Alert, view: CheckView) -> bool:
        """Whether every agent that speaks for the check's certificate sees one outside
        every band of the alert. One whose check fails sees none."""
        return not view.waiting and all(
            CertificateAlertCoreService.certificate_seen(result)
            and CertificateAlertCoreService.state(alert, result) == CERTIFICATE_SAFE
            for result in view.results
        )

    @staticmethod
    def warned(row: NotificationLog | None) -> bool:
        """Whether `row` warned of a certificate, in a band or unreadable, or records
        that the alert was switched on again after such a warning."""
        return row is not None and (
            warned_of(row.notification_hash)
            or row.notification_hash == told_before(CERTIFICATE_WARNED)
        )

    @staticmethod
    @spanned()
    async def view(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        result: CheckResult,
        decided: Mapping[UUID, datetime] | None = None,
        waiting: Collection[UUID] = (),
        away: frozenset[UUID] = frozenset(),
        *,
        held: bool = False,
    ) -> CheckView:
        """The check's certificate at `result`: of the agents that run it and still
        report, what each one says of it (`_seen_by`), those a maintenance window
        covers (`away`) included. `result` alone when the others can change nothing:
        it describes none, or a safe one with no warning to end, sent before or
        `held` now by such a window."""
        alone = CheckView.of(result)
        if not CertificateAlertCoreService.certificate_seen(result):
            return alone
        if (
            not held
            and CertificateAlertCoreService.state(alert, result) == CERTIFICATE_SAFE
            and not CertificateAlertCoreService.warned(
                await AlertCRUD.get_last_notification_for_dedup(
                    db, alert.id, check.id, skip_hashes=(PARENT_DOWN,)
                )
            )
        ):
            return alone
        across = await CheckOutageCoreService.view(
            db, check, result, decided, waiting, away
        )
        speaking: list[CheckResult] = []
        # A covered agent's failure holds the end as any: it may see the old one still.
        everyone = replace(across, away=frozenset())
        for latest in await CheckOutageCoreService.reporting(
            db, check, result, everyone
        ):
            speaking += await CertificateAlertCoreService._seen_by(db, check, latest)
        return CheckView(speaking, [], waiting=across.waiting, away=away)

    @staticmethod
    @spanned()
    async def _seen_by(
        db: AsyncSession, check: Check, latest: CheckResult
    ) -> list[CheckResult]:
        """What an agent whose newest result is `latest` says of the certificate:
        `latest` when it describes one. After a failure, the last one it saw and the
        failure itself, which is no safe certificate: the handshake may be refused for
        it. After a run that passed and read none, the last one it saw, unless that is
        older than a silent agent's result; nothing when it saw none."""
        if CertificateAlertCoreService.certificate_seen(latest):
            return [latest]
        last = await CertificateAlertCoreService._last_certificate(db, latest)
        if not latest.success:
            return [latest] if last is None else [last, latest]
        since = latest.timestamp - silent_after(check.interval_seconds)
        return [] if last is None or last.timestamp < since else [last]

    @staticmethod
    @spanned()
    async def _last_certificate(
        db: AsyncSession, before: CheckResult
    ) -> CheckResult | None:
        """The last result before `before` that describes a certificate, among the
        last `_LOOK_BACK` of its agent."""
        results = await AlertCRUD.get_recent_results_for_check(
            db,
            before.check_id,
            _LOOK_BACK,
            at_or_before=before.timestamp - timedelta(microseconds=1),
            agent_id=before.agent_id,
        )
        return next(
            (
                result
                for result in results
                if CertificateAlertCoreService.certificate_seen(result)
            ),
            None,
        )

    @staticmethod
    def _warning(alert: Alert, result: CheckResult) -> CertificateWarning:
        """What a warning of the certificate `result` describes records."""
        certificate = certificate_in(result.get_metrics())
        days = days_left(certificate)
        state = CertificateAlertCoreService.state(alert, result)
        if days is None:
            return CertificateWarning(state)
        return CertificateWarning(
            state, (expiry_day(certificate, days, result.timestamp),)
        )

    @staticmethod
    @spanned()
    async def judge(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        result: CheckResult,
        view: CheckView,
    ) -> CertificateNews:
        """What there is to tell of the certificate `result` describes, near its expiry.

        Each certificate is told of once in each band until the end is told or
        recorded, however the agents that see it come and go. One renewed within its
        band, never safe, goes on under the same warning.
        """
        now = CertificateAlertCoreService._warning(alert, result)
        told = [
            (row, read_warning(row.notification_hash or ""))
            for row in await AlertCRUD.certificate_warnings_since_end(
                db, alert.id, check.id
            )
        ]
        worst = CertificateAlertCoreService.worst(alert, view) or result
        is_worst = worst is result or CertificateAlertCoreService._warning(
            alert, worst
        ).tells_of(now)
        same = CertificateAlertCoreService._told_of(now, told)
        by_band_alone = same is not None and not same[1].expires
        if told and (same is None or (by_band_alone and now.expires)):
            was = await CertificateAlertCoreService._before(
                db, alert, check, result, now
            )
            if by_band_alone and was and was.state == CERTIFICATE_SAFE:
                # An earlier release's row says the band alone: it told of the one
                # before this.
                same = None
            elif by_band_alone and same is not None:
                # It told of each there was in the band; from here on it names them.
                await CertificateAlertCoreService._goes_on_as(
                    db,
                    *same,
                    *(
                        CertificateAlertCoreService._warning(alert, each)
                        for each in view.results
                        if CertificateAlertCoreService.certificate_seen(each)
                    ),
                    now,
                )
            elif was and was.state == now.state:
                same = CertificateAlertCoreService._told_of(was, told)
                if same is not None:
                    await CertificateAlertCoreService._goes_on_as(db, *same, now)
        if same is None:
            return CertificateNews(now.recorded(), None, is_worst=is_worst)
        row = same[0]
        return CertificateNews(row.notification_hash or "", row, is_worst=is_worst)

    @staticmethod
    @spanned()
    async def _before(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        result: CheckResult,
        now: CertificateWarning,
    ) -> CertificateWarning | None:
        """What was seen before the certificate `now` came to be in its state: the one
        it took the place of, or itself while it was still in another state. Seen by
        the result's agent, or, for a check one agent at a time speaks for, by any.
        None when nothing was."""
        results = await AlertCRUD.get_recent_results_for_check(
            db,
            result.check_id,
            _LOOK_BACK_FOR_REPLACED,
            at_or_before=result.timestamp - timedelta(microseconds=1),
            agent_id=(
                result.agent_id
                if check.assignment_mode == AssignmentMode.REPLICATE
                else None
            ),
        )
        for earlier in results:
            if CertificateAlertCoreService.certificate_seen(earlier):
                was = CertificateAlertCoreService._warning(alert, earlier)
                if was.state != now.state or not was.same_as(now):
                    return was
        return None

    @staticmethod
    def _told_of(
        now: CertificateWarning,
        told: Sequence[tuple[NotificationLog, CertificateWarning]],
    ) -> tuple[NotificationLog, CertificateWarning] | None:
        """The newest row that told of the certificate `now`, and what it records."""
        return next((each for each in told if each[1].tells_of(now)), None)

    @staticmethod
    @spanned()
    async def _goes_on_as(
        db: AsyncSession,
        row: NotificationLog,
        before: CertificateWarning,
        *now: CertificateWarning,
    ) -> None:
        """Let the warning `row` records stand for the certificates `now` too, as one
        that took the place of the one it told of within its band: what became of its
        notifications, and when it is due again, are the one warning's."""
        days = dict.fromkeys(
            day
            for each in (before, *now)
            if each.state == before.state
            for day in each.expires
        )
        await AlertCRUD.rename_state(
            db,
            row,
            CertificateWarning(before.state, tuple(days)).recorded(),
        )
