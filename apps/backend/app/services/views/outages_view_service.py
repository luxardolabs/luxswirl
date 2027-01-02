"""
Outages view service - the page that lists the last days' outages, and who is on each.
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.display_settings import current_display_settings
from app.core.exceptions import ReportsBusyException, StoredListUnreadException
from app.core.render_cache import RenderCache
from app.core.telemetry import record_exception_in_span, spanned
from app.db import end_request_transaction
from app.models.enum_model import OutageState
from app.schemas.auth_schema import AuthedUser
from app.schemas.insight_schema import MAX_OUTAGES, Outage
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.outage_acknowledgement_core_service import (
    OutageAcknowledgementCoreService,
)
from app.services.core.outage_core_service import REQUEST_SECONDS, OutageCoreService
from app.shared.logger import get_logger

# Of the time a request has, how much finding the one outage somebody is on may take: the
# list that is drawn after it needs the rest.
_ONE_OUTAGE_SECONDS = 20

logger = get_logger("luxswirl.services.outages_view")

# How far back the page offers to look, in hours.
PERIODS = ((24, "Last 24 hours"), (72, "Last 3 days"), (168, "Last 7 days"))

# How old a list may be when it is given again: an open page asks each minute.
LIST_SECONDS = 15
kept_lists = RenderCache(ttl=LIST_SECONDS, max_entries=32, max_bytes=32 * 1024 * 1024)

type DrawList = Callable[[dict[str, Any]], str]
"""Draws the list from its context (the web layer's)."""

_BADGES = {
    OutageState.ONGOING: ("Down now", "down"),
    OutageState.OVER: ("Over", "neutral"),
    OutageState.UNKNOWN: ("Not known", "unknown"),
}


def offered_period(hours: int) -> int:
    """`hours`, when the page offers it. Each period is a kept list of its own, so any
    other would be read anew at each request.

    Raises:
        ValueError: It does not
    """
    offered = [each for each, _ in PERIODS]
    if hours not in offered:
        raise ValueError(f"must be one of {', '.join(map(str, offered))}")
    return hours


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

        taken_on = u("outages.acknowledgement")
        began = urlencode({"hours": hours, "started_at": outage.started_at.isoformat()})
        label, variant = _BADGES[outage.state]
        return {
            "check_id": outage.check_id,
            "check_name": outage.check_name,
            "badge": label,
            "badge_variant": variant,
            "is_ongoing": outage.state == OutageState.ONGOING,
            "started_at": outage.started_at,
            "start_known": outage.start_known,
            "duration_seconds": outage.duration_seconds,
            "error": outage.error,
            "told": _told(outage),
            "acknowledgement": outage.acknowledgement,
            "detail_url": u("checks.show"),
            "acknowledge_url": f"{taken_on}?hours={hours}",
            "withdraw_url": f"{taken_on}?{began}",
        }

    @staticmethod
    @spanned()
    async def draw_list(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        hours: int,
        draw: DrawList,
        *,
        stop: float | None = None,
    ) -> str:
        """The outages of the last `hours`, those going on first and then the newest,
        drawn by `draw`.

        Reading them takes seconds where many checks fail often, and each open page asks
        again every minute. So one is kept for LIST_SECONDS and given to everyone of the
        same role, who read the same: it holds nothing about who asks. One drawn before
        somebody said that they are on an outage is not given after it.

        What the request has done is committed first: one that waits for another's
        reading holds no connection meanwhile.

        Raises:
            TimeoutError: A statement was cut off, whoever's reading it was, or
                another's went on past `stop`
            ReportsBusyException: It got no turn among the reports being read
        """

        async def render() -> str:
            happened = await InsightCoreService.what_happened_unless_cut_off(
                db, current_user.role, hours, limit=MAX_OUTAGES, stop=stop
            )
            return draw(
                {
                    "columns": [
                        {"label": label}
                        for label in (
                            "Check",
                            "Began",
                            "Lasted",
                            "Notified",
                            "Who is on it",
                        )
                    ],
                    "outages": [
                        OutagesViewService._row(request, outage, hours)
                        for outage in happened.outages
                    ],
                    "outage_count": happened.outage_count,
                    "counted_all": happened.counted_all,
                    "going_on": sum(
                        outage.state == OutageState.ONGOING
                        for outage in happened.outages
                    ),
                }
            )

        taken_on = await OutageAcknowledgementCoreService.version(db)
        await end_request_transaction(db)
        return await kept_lists.get(
            (current_user.role, hours, current_display_settings(), taken_on),
            render,
            wait=None if stop is None else OutageCoreService.seconds_left(stop),
        )

    @staticmethod
    @spanned()
    async def build_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        hours: int,
        draw: DrawList,
    ) -> dict[str, Any]:
        """The page, its list drawn by `draw`."""

        def u(name: str) -> str:
            return str(request.url_for(name).path)

        return {
            "current_user": current_user,
            "page_title": "Outages",
            "hours": hours,
            "periods": PERIODS,
            "list_html": await OutagesViewService.draw_list(
                db, request, current_user, hours, draw
            ),
            "page_url": u("outages.index"),
            "list_url": f"{u('outages.list')}?hours={hours}",
        }

    @staticmethod
    @spanned()
    async def _list_after(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        hours: int,
        draw: DrawList,
        stop: float,
        said: str,
    ) -> str:
        """The list as it is once what `said` tells of was stored, which is committed
        first.

        Raises:
            SQLAlchemyError: It could not be stored
            StoredListUnreadException: It is stored, and the list could not be read by
                `stop`, or the database failed at it
        """
        await end_request_transaction(db)
        try:
            return await OutagesViewService.draw_list(
                db, request, current_user, hours, draw, stop=stop
            )
        except (TimeoutError, ReportsBusyException, SQLAlchemyError) as exc:
            record_exception_in_span(exc)
            logger.warning("The outages could not be read again", exc_info=True)
            raise StoredListUnreadException(said) from exc

    @staticmethod
    @spanned(ids=("check_id",))
    async def acknowledge(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        check_id: UUID,
        started_at: datetime,
        hours: int,
        draw: DrawList,
    ) -> tuple[str, str]:
        """Say that the user is on it: what to tell them, and the list as it is now,
        which both have one time for."""
        stop = OutageCoreService.stop_after(REQUEST_SECONDS)
        given = await OutageAcknowledgementCoreService.acknowledge(
            db,
            current_user.username,
            check_id,
            started_at,
            stop=OutageCoreService.stop_after(_ONE_OUTAGE_SECONDS, stop),
        )
        said = "You are on it"
        if given.acknowledged_by != current_user.username:
            said = f"{given.acknowledged_by} is on it already"
        return said, await OutagesViewService._list_after(
            db, request, current_user, hours, draw, stop, said
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def withdraw(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        check_id: UUID,
        started_at: datetime,
        hours: int,
        draw: DrawList,
    ) -> tuple[str, str]:
        """Say that nobody is on it, and the rest as `acknowledge` does."""
        stop = OutageCoreService.stop_after(REQUEST_SECONDS)
        await OutageAcknowledgementCoreService.withdraw(
            db,
            current_user.username,
            check_id,
            started_at,
            stop=OutageCoreService.stop_after(_ONE_OUTAGE_SECONDS, stop),
        )
        said = "Nobody is on it now"
        return said, await OutagesViewService._list_after(
            db, request, current_user, hours, draw, stop, said
        )
