"""
Alerting router - the page that says whether anybody would be told of an outage, the
alerts about LuxSwirl itself, and the outside address told that the server is alive.

Any signed-in user reads the page; alerts and snoozes are an editor's, and the outside
address, a credential, is an admin's.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.query_params import ExpectedCount
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.models.enum_model import AlertingFinding
from app.services.views.alerting_view_service import AlertingViewService
from app.web.alerting_forms import (
    OutsideWatchFields,
    PlatformAlertFields,
    StarterAlertFields,
)
from app.web.deps import (
    AdminUserWeb,
    AdminUserWebNoSession,
    CurrentUserWeb,
    EditorUserWeb,
)
from app.web.hx_responses import hx_empty_with_toast
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Alerting"], include_in_schema=False)

_SAVED: dict[str, Any] = {"closeSidePanel": {}, "refreshPage": {}}
_REFRESH: dict[str, Any] = {"refreshPage": {}}
_ALERT_FORM = "partials/panels/alerting/platform_alert_panel.html"


@router.get("/alerting", response_class=HTMLResponse, name="alerting.index")
async def alerting_page(
    request: Request,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Whether anybody would be told."""
    enrich_span_from_user(current_user)
    context = await AlertingViewService.build_page_context(db, request, current_user)
    return templates.TemplateResponse(request, "pages/alerting.html", context)


# ── The alerts an install lacks ──────────────────────────────────────────────


@router.get(
    "/alerting/starter-alerts",
    response_class=HTMLResponse,
    name="alerting.starter_alerts.new",
)
async def starter_alerts_form(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The missing alerts, to tick."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/panels/alerting/starter_alerts_panel.html",
        await AlertingViewService.build_starter_form(db, request, current_user),
    )


@router.post(
    "/alerting/starter-alerts",
    response_class=HTMLResponse,
    name="alerting.starter_alerts.create",
)
async def add_starter_alerts(
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[StarterAlertFields, Depends()],
) -> Response:
    """Make those ticked."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.add_starters(
        db, fields.alerts, fields.provider_ids
    )
    return hx_empty_with_toast(said, extra_events=_SAVED)


# ── Alerts about LuxSwirl itself ─────────────────────────────────────────────


@router.get(
    "/alerting/platform-alerts/new",
    response_class=HTMLResponse,
    name="alerting.platform_alerts.new",
)
async def new_platform_alert(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        _ALERT_FORM,
        await AlertingViewService.build_platform_alert_form(db, request, current_user),
    )


@router.post(
    "/alerting/platform-alerts",
    response_class=HTMLResponse,
    name="alerting.platform_alerts.create",
)
async def create_platform_alert(
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[PlatformAlertFields, Depends()],
) -> Response:
    """Make one."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.save_platform_alert(
        db, alert_id=None, **vars(fields)
    )
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.get(
    "/alerting/platform-alerts/{alert_id}/edit",
    response_class=HTMLResponse,
    name="alerting.platform_alerts.edit",
)
async def edit_platform_alert(
    request: Request,
    alert_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        _ALERT_FORM,
        await AlertingViewService.build_platform_alert_form(
            db, request, current_user, alert_id
        ),
    )


@router.post(
    "/alerting/platform-alerts/{alert_id}",
    response_class=HTMLResponse,
    name="alerting.platform_alerts.update",
)
async def update_platform_alert(
    alert_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[PlatformAlertFields, Depends()],
) -> Response:
    """Save the form."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.save_platform_alert(
        db, alert_id=alert_id, **vars(fields)
    )
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.delete(
    "/alerting/platform-alerts/{alert_id}",
    response_class=HTMLResponse,
    name="alerting.platform_alerts.delete",
)
async def delete_platform_alert(
    alert_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    enrich_span_from_user(current_user)
    await AlertingViewService.delete_platform_alert(db, alert_id)
    return hx_empty_with_toast("Alert deleted", extra_events=_REFRESH)


# ── What is left so on purpose ────────────────────────────────────────────────


@router.post(
    "/alerting/accepted/{finding}",
    response_class=HTMLResponse,
    name="alerting.accepted.set",
)
async def accept_finding(
    finding: AlertingFinding,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    expected_count: ExpectedCount = None,
) -> Response:
    """Leave a finding as it is, of the number of checks the page showed."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.accept_finding(
        db, finding, expected_count, current_user
    )
    return hx_empty_with_toast(said, extra_events=_REFRESH)


@router.delete(
    "/alerting/accepted/{finding}",
    response_class=HTMLResponse,
    name="alerting.accepted.delete",
)
async def take_back_finding(
    finding: AlertingFinding,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Show it as something to see to again."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.take_back_finding(db, finding, current_user)
    return hx_empty_with_toast(said, extra_events=_REFRESH)


# ── A problem ────────────────────────────────────────────────────────────────


@router.post(
    "/alerting/problems/{problem_id}/snooze",
    response_class=HTMLResponse,
    name="alerting.problems.snooze",
)
async def snooze_problem(
    problem_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Tell nobody of it for a day."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.snooze_problem(
        db, problem_id, current_user, on=True
    )
    return hx_empty_with_toast(said, extra_events=_REFRESH)


@router.delete(
    "/alerting/problems/{problem_id}/snooze",
    response_class=HTMLResponse,
    name="alerting.problems.unsnooze",
)
async def unsnooze_problem(
    problem_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Tell of it again."""
    enrich_span_from_user(current_user)
    said = await AlertingViewService.snooze_problem(
        db, problem_id, current_user, on=False
    )
    return hx_empty_with_toast(said, extra_events=_REFRESH)


# ── The outside address ──────────────────────────────────────────────────────


@router.get(
    "/alerting/outside-watch",
    response_class=HTMLResponse,
    name="alerting.outside_watch.edit",
)
async def outside_watch_form(
    request: Request,
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """Its form, which never shows the address."""
    enrich_span_from_user(current_user)
    return templates.TemplateResponse(
        request,
        "partials/settings/outside_watch/outside_watch_panel.html",
        await AlertingViewService.build_outside_form(db, request, current_user),
    )


@router.post(
    "/alerting/outside-watch",
    response_class=HTMLResponse,
    name="alerting.outside_watch.update",
)
async def save_outside_watch(
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[OutsideWatchFields, Depends()],
) -> Response:
    enrich_span_from_user(current_user)
    said = await AlertingViewService.save_outside_watch(db, **vars(fields))
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.post(
    "/alerting/outside-watch/call",
    response_class=HTMLResponse,
    name="alerting.outside_watch.call",
)
async def call_outside_watch(current_user: AdminUserWebNoSession) -> Response:
    """Call it now."""
    enrich_span_from_user(current_user)
    said, went = await AlertingViewService.call_outside()
    return hx_empty_with_toast(
        said, "success" if went else "error", extra_events=_REFRESH
    )


@router.delete(
    "/alerting/outside-watch",
    response_class=HTMLResponse,
    name="alerting.outside_watch.delete",
)
async def forget_outside_watch(
    current_user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    enrich_span_from_user(current_user)
    await AlertingViewService.forget_outside(db)
    return hx_empty_with_toast("The address is forgotten", extra_events=_REFRESH)
