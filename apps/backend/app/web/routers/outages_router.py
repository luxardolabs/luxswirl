"""
Outages router - the page that lists outages, and the button that says "I'm on it".

Any signed-in user reads it and acknowledges an outage, as any may snooze an alert.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.insight_schema import MAX_HOURS
from app.schemas.outage_acknowledgement_schema import OutageStart
from app.services.views.outages_view_service import OutagesViewService
from app.web.deps import CurrentUserWeb
from app.web.hx_responses import hx_toast_trigger
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Outages"], include_in_schema=False)

_LIST = "partials/outages/outage_list.html"


def _draw(context: dict[str, Any]) -> str:
    return templates.get_template(_LIST).render(context)


Hours = Annotated[int, Query(ge=1, le=MAX_HOURS)]


@router.get("/outages", response_class=HTMLResponse, name="outages.index")
async def outages_page(
    request: Request,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Hours = 24,
) -> HTMLResponse:
    """The outages of the last hours."""
    context = await OutagesViewService.build_context(
        db, request, current_user, hours, _draw
    )
    return templates.TemplateResponse(request, "pages/outages.html", context)


@router.get("/outages/partials/list", response_class=HTMLResponse, name="outages.list")
async def outages_list(
    request: Request,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Hours = 24,
) -> HTMLResponse:
    """The page's list, which it asks for again each minute."""
    return HTMLResponse(
        await OutagesViewService.draw_list(db, request, current_user, hours, _draw)
    )


@router.post(
    "/outages/{check_id}/acknowledgement",
    response_class=HTMLResponse,
    name="outages.acknowledgement",
)
async def acknowledge_outage(
    request: Request,
    check_id: UUID,
    started_at: Annotated[OutageStart, Form()],
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Hours = 24,
) -> HTMLResponse:
    """Say that the user is on the check's outage; answers the list as it is now."""
    said = await OutagesViewService.acknowledge(db, current_user, check_id, started_at)
    return HTMLResponse(
        await OutagesViewService.draw_list(db, request, current_user, hours, _draw),
        headers={"HX-Trigger": hx_toast_trigger(said)},
    )


@router.delete(
    "/outages/{check_id}/acknowledgement",
    response_class=HTMLResponse,
    name="outages.acknowledgement.delete",
)
async def withdraw_outage_acknowledgement(
    request: Request,
    check_id: UUID,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    hours: Hours = 24,
) -> HTMLResponse:
    """Say that nobody is on it; answers the list as it is now."""
    said = await OutagesViewService.withdraw(db, current_user, check_id)
    return HTMLResponse(
        await OutagesViewService.draw_list(db, request, current_user, hours, _draw),
        headers={"HX-Trigger": hx_toast_trigger(said)},
    )
