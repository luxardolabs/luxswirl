"""
Summary reports router - web UI for the weekly and monthly reports by email.

Any signed-in user reads the page and what a report says; every change, and sending one,
is an editor's.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.summary_reports_view_service import SummaryReportsViewService
from app.web.deps import CurrentUserWeb, EditorUserWeb
from app.web.hx_responses import hx_empty_with_toast
from app.web.summary_report_form import SummaryReportFields
from app.web.templates import templates

router = APIRouter(tags=["Web UI - Summary reports"], include_in_schema=False)

_FORM = "partials/panels/summary_reports/report_form_panel.html"
_REPORT = "partials/panels/summary_reports/report_panel.html"
_SAVED: dict[str, Any] = {"closeSidePanel": {}, "refreshPage": {}}


@router.get(
    "/summary-reports", response_class=HTMLResponse, name="summary_reports.index"
)
async def summary_reports_page(
    request: Request,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The reports, when each is due, and how the last one went."""
    enrich_span_from_user(current_user)
    context = await SummaryReportsViewService.build_list_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, "pages/summary_reports.html", context)


@router.get(
    "/summary-reports/new", response_class=HTMLResponse, name="summary_reports.new"
)
async def new_summary_report(
    request: Request,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The empty form."""
    enrich_span_from_user(current_user)
    context = await SummaryReportsViewService.build_new_context(
        db, request, current_user
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.post(
    "/summary-reports", response_class=HTMLResponse, name="summary_reports.create"
)
async def create_summary_report(
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[SummaryReportFields, Depends()],
) -> Response:
    """Make a report."""
    enrich_span_from_user(current_user)
    said = await SummaryReportsViewService.create(db, current_user, fields.as_dict())
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.get(
    "/summary-reports/{report_id}/edit",
    response_class=HTMLResponse,
    name="summary_reports.edit",
)
async def edit_summary_report(
    request: Request,
    report_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The form of one report."""
    enrich_span_from_user(current_user)
    context = await SummaryReportsViewService.build_edit_context(
        db, request, current_user, report_id
    )
    return templates.TemplateResponse(request, _FORM, context)


@router.get(
    "/summary-reports/{report_id}/preview",
    response_class=HTMLResponse,
    name="summary_reports.preview",
)
async def preview_summary_report(
    request: Request,
    report_id: UUID,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """What the report would say now."""
    enrich_span_from_user(current_user)
    context = await SummaryReportsViewService.build_preview_context(
        db, current_user, report_id
    )
    return templates.TemplateResponse(request, _REPORT, context)


@router.get(
    "/summary-reports/{report_id}/last",
    response_class=HTMLResponse,
    name="summary_reports.last",
)
async def last_summary_report(
    request: Request,
    report_id: UUID,
    current_user: CurrentUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """The last one made: what it said, and how it went."""
    enrich_span_from_user(current_user)
    context = await SummaryReportsViewService.build_last_context(
        db, current_user, report_id
    )
    return templates.TemplateResponse(request, _REPORT, context)


@router.post(
    "/summary-reports/{report_id}",
    response_class=HTMLResponse,
    name="summary_reports.update",
)
async def update_summary_report(
    report_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    fields: Annotated[SummaryReportFields, Depends()],
) -> Response:
    """Save the form."""
    enrich_span_from_user(current_user)
    said = await SummaryReportsViewService.update(
        db, current_user, report_id, fields.as_dict()
    )
    return hx_empty_with_toast(said, extra_events=_SAVED)


@router.post(
    "/summary-reports/{report_id}/send",
    response_class=HTMLResponse,
    name="summary_reports.send",
)
async def send_summary_report(
    report_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Make it now, and have it sent within a minute."""
    enrich_span_from_user(current_user)
    await SummaryReportsViewService.send(db, current_user, report_id)
    return hx_empty_with_toast(
        "The report goes out within a minute", extra_events={"refreshPage": {}}
    )


@router.delete(
    "/summary-reports/{report_id}",
    response_class=HTMLResponse,
    name="summary_reports.delete",
)
async def delete_summary_report(
    report_id: UUID,
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Delete a report."""
    enrich_span_from_user(current_user)
    await SummaryReportsViewService.delete(db, current_user, report_id)
    return hx_empty_with_toast("Report deleted")
