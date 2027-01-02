"""
Heartbeat group news - says once that a group's key made a heartbeat.

A mistyped hostname makes one as a real one does, and a key that leaked can make many, so
somebody is told of each. It is news and no outage: nothing is resent, and nothing ends.
It goes out through the alerts about LuxSwirl itself (platform_health), whose providers
are the ones an operator chose for the server's own words; with none that is on, nobody is
told, and the Alerting page says that the alert is missing. The groups page shows them all
the same.

The platform watch's job runs it every minute, so what the hosts of a group make as their
job first runs is one notification a group and not one a host.
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import NEW_HEARTBEATS
from app.core.job_output import without_links
from app.core.telemetry import spanned
from app.crud.alert_crud import AlertCRUD
from app.crud.heartbeat_group_crud import HeartbeatGroupCRUD
from app.models.enum_model import AlertNews, AlertTriggerType
from app.notifications.providers.base import NotificationContext
from app.services.core.notification_core_service import NotificationCoreService

# The most names one notification lists, and how much of each.
_NAMED = 10
_NAME_CHARS = 64


def _names(names: Sequence[str]) -> str:
    """The first of them, which whoever has the key chose: no mail reader is to make a
    link of one."""
    shown = [
        without_links(name if len(name) <= _NAME_CHARS else f"{name[:_NAME_CHARS]}…")
        for name in names[:_NAMED]
    ]
    more = len(names) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")


class HeartbeatGroupNewsCoreService:
    """Tells of the heartbeats that a group's key made."""

    @staticmethod
    @spanned()
    async def tell(db: AsyncSession, now: datetime) -> int:
        """Queue one notification for each group with heartbeats made since the last
        pass, through every alert about LuxSwirl itself; how many groups there were."""
        made = await HeartbeatGroupCRUD.take_untold(db, now)
        if not made:
            return 0
        for alert in await AlertCRUD.list_enabled_alerts_by_trigger(
            db, (AlertTriggerType.PLATFORM_HEALTH,)
        ):
            mappings = await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert.id
            )
            providers: list[UUID] = [
                mapping.notification_provider.id for mapping in mappings
            ]
            if not providers:
                continue
            for (_, group_name), names in made.items():
                await NotificationCoreService.queue_notifications(
                    db,
                    providers,
                    NotificationContext(
                        check_name=group_name,
                        check_type="heartbeat",
                        target="",
                        agent_id=None,
                        status="success",
                        success=True,
                        news=AlertNews.NEW_HEARTBEAT,
                        timestamp=now.isoformat(),
                        detail=(
                            f"{_names(names)}. Made by the first call with the group's "
                            "key. A mistyped name makes one too: delete what is no job "
                            "of yours"
                        ),
                        alert_name=alert.name,
                        alert_description=alert.description,
                        custom_subject=alert.custom_subject,
                        custom_message=alert.custom_message,
                    ),
                    alert_id=alert.id,
                    check_result_id=None,
                    check_result_timestamp=None,
                    notification_hash=NEW_HEARTBEATS,
                )
        return len(made)
