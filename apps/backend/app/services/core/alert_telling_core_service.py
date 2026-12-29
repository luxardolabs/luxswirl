"""
Alert telling - whether anyone was told of an outage, and telling it late.

An outage's notification can end unsent at every provider: the provider was
disabled, the pair snoozed between the decision and the delivery, the delivery
failed for good, or a rate limit dropped it. (One that some of its recipients
got, or that was cut off with its request sent, reached somebody, or may have,
whatever its row's status: `NotificationLog.reached`.) Nobody knows of that outage, so it
is not one the alert announced: while it goes on it is announced again, once a
provider can be sent it (`due_again`), and its end is not told.

The outage's own results (or the silence pass) ask, so an outage that ended is
never announced late, and nothing has to notice that a provider works again: the
announcement is tried, at a pace that never floods a provider.
"""

from collections.abc import Collection
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import (
    CERTIFICATE_SAFE,
    CERTIFICATE_WARNED,
    ENDED_OUTAGES,
    OUTAGE_STATES,
    recorded_as,
    told_as,
    told_before,
)
from app.core.datetime_utils import utc_now
from app.crud.alert_crud import AlertCRUD
from app.crud.notification_log_crud import NotificationLogCRUD, OutageDelivery
from app.models.alert_model import Alert
from app.models.enum_model import AlertTriggerType, NotificationStatus
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider

# How long after an outage's delivery failed for good it is announced again: a
# provider that refuses is tried a few times an hour, not at every result.
FAILED_AGAIN_AFTER = timedelta(hours=1)
# The longest rate-limit window read, a year: a longer one stored could overflow.
_LONGEST_WINDOW_MINUTES = 525_600


class AlertTellingCoreService:
    """Decides whether an outage was told, and when an untold one is."""

    @staticmethod
    async def was_told(db: AsyncSession, alert: Alert, outage: NotificationLog) -> bool:
        """Whether the outage `outage` is the newest row of reached somebody, or
        may have, or still may; before the alert was switched on again, too."""
        state = AlertTellingCoreService._outage_state(alert, outage)
        if state is None or outage.notification_hash not in told_as(state):
            return True
        delivery = await NotificationLogCRUD.outage_delivery(db, outage, told_as(state))
        return delivery.reached or delivery.awaiting

    @staticmethod
    async def to_remind(
        db: AsyncSession, alert: Alert, outage: NotificationLog, *, told_only: bool
    ) -> frozenset[UUID]:
        """The providers a reminder of the outage `outage` is the newest row of can go
        to now; with `told_only`, none while it has reached nobody.

        Not one that has yet to be sent the last notification of it, or they would pile
        up at a provider that is down; nor one that is disabled, whose rate limit has
        no room, or whose last delivery failed for good lately and reached nobody. No row is written for
        those, so none counts against `max_resends`, and the outage's next result or
        pass asks again. One a maintenance window puts off holds up nothing: it gives
        way to what is decided now (`MaintenanceHoldCoreService.over`).
        """
        delivery = await AlertTellingCoreService._delivery(db, alert, outage)
        if told_only and (delivery is None or not delivery.reached):
            return frozenset()
        now = utc_now()
        pause = FAILED_AGAIN_AFTER
        if alert.resend_interval_minutes is not None:
            pause = min(pause, timedelta(minutes=alert.resend_interval_minutes))
        found: set[UUID] = set()
        for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
            db, alert.id
        ):
            provider = mapping.notification_provider
            if not provider.is_enabled:
                continue
            if delivery is not None:
                if provider.id in delivery.on_the_way:
                    continue
                status, ended_at = delivery.ended.get(provider.id, (None, now))
                refused = (
                    status == NotificationStatus.FAILED
                    and provider.id not in delivery.arrived
                )
                if refused and now < ended_at + pause:
                    continue
            if await AlertTellingCoreService._has_room(db, provider, now):
                found.add(provider.id)
        return frozenset(found)

    @staticmethod
    async def due_again(
        db: AsyncSession, alert: Alert, outage: NotificationLog
    ) -> bool:
        """Whether an outage that goes on, `outage` its newest row, is to be
        announced now although it was decided before: it reached nobody, awaits
        no delivery, and a provider can be tried.

        A provider that was not tried (disabled then, or the pair snoozed) can
        be once it is enabled. One whose delivery failed for good can be after
        `FAILED_AGAIN_AFTER`. One whose rate limit dropped it can be once its
        window has room for what already awaits it and this. One that a maintenance
        window puts off is announced by whoever may tell of it now, and gives way to
        that (`MaintenanceHoldCoreService.over`).
        """
        waits = (NotificationStatus.PENDING, NotificationStatus.RETRYING)
        if outage.status not in (
            NotificationStatus.SUPPRESSED,
            NotificationStatus.FAILED,
            NotificationStatus.RATE_LIMITED,
        ) and not (outage.status in waits and outage.held_by is not None):
            return False
        delivery = await AlertTellingCoreService._delivery(db, alert, outage)
        if delivery is None or delivery.reached:
            return False
        if delivery.awaiting:
            return delivery.put_off
        now = utc_now()
        for mapping in await AlertCRUD.list_active_notif_mappings_for_alert(
            db, alert.id
        ):
            provider = mapping.notification_provider
            ended = delivery.ended.get(provider.id)
            if ended is None or not provider.is_enabled:
                continue
            status, ended_at = ended
            if status == NotificationStatus.FAILED:
                can_be_tried = now >= ended_at + FAILED_AGAIN_AFTER
            elif status == NotificationStatus.RATE_LIMITED:
                can_be_tried = await AlertTellingCoreService._has_room(
                    db, provider, now
                )
            else:
                can_be_tried = True
            if can_be_tried:
                return True
        return False

    @staticmethod
    async def ends_untold_outage(db: AsyncSession, recovery: NotificationLog) -> bool:
        """Whether the recovery row `recovery`, about to be delivered, tells of
        the end of an outage that reached nobody. One with no outage recorded
        before it (its rows purged) is delivered. The outage is the one the row's
        own state ends, whatever the alert's trigger was changed to since."""
        outage = ENDED_OUTAGES.get(recovery.notification_hash or "")
        if recovery.notification_hash == CERTIFICATE_SAFE:
            # Each band warned of is a state of its own.
            states: Collection[str] = await NotificationLogCRUD.certificate_warnings(
                db, recovery.alert_id, recovery.check_id
            )
            if told_before(CERTIFICATE_WARNED) in states:
                # From before the alert was switched on again: the warning's own row
                # may be purged, and it is taken as told.
                return False
        else:
            states = told_as(outage) if outage is not None else ()
        if not states:
            return False
        delivery = await NotificationLogCRUD.outage_delivery(
            db, recovery, states, before=recovery.decision_seq
        )
        return bool(delivery.ended or delivery.awaiting) and not delivery.reached

    @staticmethod
    def _outage_state(alert: Alert, outage: NotificationLog) -> str | None:
        """The state the alert's outages are recorded in: for a certificate, the
        band `outage` warned of. None for a trigger type this release does not
        know."""
        if alert.trigger_type is None:
            return None
        if alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY:
            state = outage.notification_hash
            return state if state != CERTIFICATE_SAFE else None
        return OUTAGE_STATES.get(alert.trigger_type)

    @staticmethod
    async def _delivery(
        db: AsyncSession, alert: Alert, outage: NotificationLog
    ) -> OutageDelivery | None:
        """What became of the outage's notifications, or None when `outage` is
        not in the state its alert's outages are recorded in (one an older
        release wrote its own way)."""
        state = AlertTellingCoreService._outage_state(alert, outage)
        if state is None or outage.notification_hash not in recorded_as(state):
            return None
        return await NotificationLogCRUD.outage_delivery(db, outage, recorded_as(state))

    @staticmethod
    async def _has_room(
        db: AsyncSession, provider: NotificationProvider, now: datetime
    ) -> bool:
        """Whether the provider's rate limit leaves room for one more, what it
        was sent within the window and all that awaits it counted, so that no
        more is queued than the window takes."""
        limit, minutes = provider.rate_limit_count, provider.rate_limit_window_minutes
        if not limit or not minutes:
            return True
        window = timedelta(minutes=min(minutes, _LONGEST_WINDOW_MINUTES))
        taken = await NotificationLogCRUD.count_reached_or_awaiting(
            db, provider.id, now - window
        )
        return taken < limit
