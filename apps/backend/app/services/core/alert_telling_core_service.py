"""
Alert telling - whether anyone was told of an outage, and what became of it at each
provider.

An outage's notification can end unsent at every provider: the provider was
disabled, the pair snoozed between the decision and the delivery, the delivery
failed for good, or a rate limit dropped it. (One that some of its recipients
got, or that was cut off with its request sent, reached somebody, or may have,
whatever its row's status: `NotificationLog.reached`.) Nobody knows of that outage, so it
is not one the alert announced, and its end is not told. While it goes on each provider
is told as soon as it can be (`AlertResendCoreService`, from `standings`).
"""

from collections.abc import Collection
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
from app.core.telemetry import spanned
from app.crud.notification_log_crud import NotificationLogCRUD, ProviderStanding
from app.models.alert_model import Alert
from app.models.enum_model import AlertTriggerType
from app.models.notification_log_model import NotificationLog


class AlertTellingCoreService:
    """Reads whether an outage was told, and to whom."""

    @staticmethod
    @spanned()
    async def was_told(db: AsyncSession, alert: Alert, outage: NotificationLog) -> bool:
        """Whether the outage `outage` is the newest row of reached somebody, or
        may have, or still may; before the alert was switched on again, too."""
        state = AlertTellingCoreService._outage_state(alert, outage)
        if state is None or outage.notification_hash not in told_as(state):
            return True
        standings = await NotificationLogCRUD.outage_standings(
            db, outage, told_as(state)
        )
        return any(each.told or each.awaiting for each in standings.values())

    @staticmethod
    def is_outage(alert: Alert, row: NotificationLog) -> bool:
        """Whether `row` records the alert's outage, or a certificate it warned of."""
        state = AlertTellingCoreService._outage_state(alert, row)
        return state is not None and row.notification_hash in recorded_as(state)

    @staticmethod
    @spanned()
    async def standings(
        db: AsyncSession, alert: Alert, row: NotificationLog
    ) -> dict[UUID, ProviderStanding]:
        """What each provider was told of the state that `row`, the alert's newest for
        its subject, records: a certificate's in its band, however the warnings of
        others came between."""
        state = row.notification_hash
        return await NotificationLogCRUD.outage_standings(
            db, row, recorded_as(state) if state is not None else ()
        )

    @staticmethod
    @spanned()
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
        standings = await NotificationLogCRUD.outage_standings(
            db, recovery, states, before=recovery.decision_seq
        )
        return bool(standings) and not any(each.told for each in standings.values())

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
