"""
Outages view service - the page that lists the last days' outages, and who is on each.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import OutageState
from app.schemas.auth_schema import AuthedUser
from app.schemas.insight_schema import MAX_OUTAGES, Outage
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.outage_acknowledgement_core_service import (
    OutageAcknowledgementCoreService,
)

# How far back the page offers to look, in hours.
PERIODS = ((24, "Last 24 hours"), (72, "Last 3 days"), (168, "Last 7 days"))

_BADGES = {
    OutageState.ONGOING: ("Down now", "danger"),
    OutageState.OVER: ("Over", "neutral"),
    OutageState.UNKNOWN: ("Not known", "warning"),
}


def _told(outage: Outage) -> str:
    """Whether anybody heard of it, in words."""
    if outage.told:
        return "Yes"
    return f"Held: {', '.join(outage.held_by)}" if outage.held_by else "Nobody"


class OutagesViewService:
    """Context and form handling for the Outages page."""

    @staticmethod
    def _row(request: Request, outage: Outage, hours: int) -> dict[str, Any]:
        def u(name: str) -> str:
            return str(request.url_for(name, check_id=outage.check_id).path)

        label, variant = _BADGES[outage.state]
        return {
            "check_id": outage.check_id,
            "check_name": outage.check_name,
            "badge": label,
            "badge_variant": variant,
            "is_ongoing": outage.state == OutageState.ONGOING,
            "started_at": outage.started_at,
            "duration_seconds": outage.duration_seconds,
            "error": outage.error,
            "told": _told(outage),
            "acknowledgement": outage.acknowledgement,
            "detail_url": u("checks.show"),
            "acknowledgement_url": f"{u('outages.acknowledgement')}?hours={hours}",
        }

    @staticmethod
    async def build_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, hours: int
    ) -> dict[str, Any]:
        """The outages of the last `hours`: those going on first, then the newest."""
        happened = await InsightCoreService.what_happened(
            db, current_user.role, hours, limit=MAX_OUTAGES
        )

        def u(name: str) -> str:
            return str(request.url_for(name).path)

        return {
            "current_user": current_user,
            "page_title": "Outages",
            "hours": hours,
            "periods": PERIODS,
            "columns": [
                {"label": label}
                for label in ("Check", "Began", "Lasted", "Notified", "Who is on it")
            ],
            "outages": [
                OutagesViewService._row(request, outage, hours)
                for outage in happened.outages
            ],
            "outage_count": happened.outage_count,
            "counted_all": happened.counted_all,
            "going_on": sum(
                outage.state == OutageState.ONGOING for outage in happened.outages
            ),
            "page_url": u("outages.index"),
            "list_url": f"{u('outages.list')}?hours={hours}",
        }

    @staticmethod
    async def acknowledge(
        db: AsyncSession, current_user: AuthedUser, check_id: UUID, started_at: datetime
    ) -> str:
        """Say that the user is on it, and what to tell them."""
        given = await OutageAcknowledgementCoreService.acknowledge(
            db, current_user.username, check_id, started_at
        )
        if given.acknowledged_by != current_user.username:
            return f"{given.acknowledged_by} is on it already"
        return "You are on it"

    @staticmethod
    async def withdraw(
        db: AsyncSession, current_user: AuthedUser, check_id: UUID
    ) -> str:
        """Say that nobody is on it."""
        await OutageAcknowledgementCoreService.withdraw(
            db, current_user.username, check_id
        )
        return "Nobody is on it now"
