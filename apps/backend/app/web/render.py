"""Shared HTMX render helpers for web routers.

Web routers must contain ONLY route handlers — the small,
repeated "render an error/status partial" helpers that used to be duplicated as
module-level functions in each router live here instead. This module is not a
router, so it owns these `templates.TemplateResponse`
builders.
"""

from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.auth_schema import AuthedUser
from app.schemas.check_schema import BulkCheckCreateSummary
from app.services.views.maintenance_job_view_service import MaintenanceJobViewService
from app.services.views.notification_logs_view_service import (
    NotificationLogsViewService,
)
from app.web.hx_responses import hx_toast_trigger, hx_trigger
from app.web.templates import templates


def error_partial(
    request: Request,
    current_user: AuthedUser | None,
    error: str,
    status_code: int = status.HTTP_400_BAD_REQUEST,
) -> Response:
    """Render the management error card (HTMX swap target)."""
    return templates.TemplateResponse(
        request,
        "partials/error_message.html",
        {"request": request, "current_user": current_user, "error": error},
        status_code=status_code,
    )


def settings_error_partial(
    request: Request,
    current_user: AuthedUser | None,
    error: str,
    status_code: int = status.HTTP_400_BAD_REQUEST,
) -> Response:
    """Render the admin surface's error card (HTMX swap target)."""
    return templates.TemplateResponse(
        request,
        "partials/settings/error_message.html",
        {"request": request, "current_user": current_user, "error": error},
        status_code=status_code,
    )


def error_page(
    request: Request,
    current_user: AuthedUser | None,
    error: str,
    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
    page_title: str = "Error",
) -> Response:
    """Render the full error page."""
    return templates.TemplateResponse(
        request,
        "pages/error.html",
        {"current_user": current_user, "error": error, "page_title": page_title},
        status_code=status_code,
    )


def public_error_page(
    request: Request,
    error: str,
    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
    *,
    title: str = "Something went wrong",
) -> Response:
    """Render a branded error on the public status layout — no admin sidebar /
    current_user (unlike error_page). For the anonymous public status route."""
    return templates.TemplateResponse(
        request,
        "pages/public_error.html",
        {
            "error": error,
            "error_title": title,
            "page_title": title,
            "status_page": None,
        },
        status_code=status_code,
    )


def render_error_response(
    request: Request,
    status_code: int,
    message: str,
    *,
    error_code: str = "INTERNAL_ERROR",
    detail: Any = None,
) -> Response:
    """Content-negotiated error response — the single place that turns an
    (status, message) into a response, matching the fleet pattern (luxwx
    `create_error_response`, boutique `render_error_response`):

    - API request (path under /api/ or Accept: application/json) -> JSON
    - HTMX request (HX-Request: true)  -> empty body + showToast toast, no swap
    - Web request                      -> full HTML error page

    main.py's exception handlers call this so routers and services can raise
    and never render errors (or roll back) themselves. The HTMX branch returns
    an empty body with HX-Reswap=none so the failed action's target is left
    intact and the user just sees an error toast.
    """
    api_root = request.app.url_path_for("api.root.show")
    wants_json = request.url.path.startswith(f"{api_root}/") or (
        "application/json" in request.headers.get("accept", "")
    )
    if wants_json:
        # The API's one error model (ErrorResponse, app/schemas/envelope_schema.py),
        # with the domain error's detail beside it when it has one.
        request_id = getattr(request.state, "request_id", None)
        content: dict[str, Any] = {
            "error": error_code,
            "message": message,
            "errors": [],
            "request_id": request_id if isinstance(request_id, str) else None,
        }
        if detail is not None:
            content["detail"] = detail
        return JSONResponse(status_code=status_code, content=content)
    return render_web_error(request, status_code, message)


def render_web_error(request: Request, status_code: int, message: str) -> Response:
    """The web answer to an error: an HTMX request gets an empty body and the
    error toast, with its target left as it was; a page the full error page."""
    if request.headers.get("HX-Request") == "true":
        return HTMLResponse(
            content="",
            status_code=status_code,
            headers={
                "HX-Trigger": hx_toast_trigger(message, kind="error"),
                "HX-Reswap": "none",
            },
        )

    return error_page(request, None, message, status_code=status_code)


def _status_context(
    kind: str, message: str, extra: dict[str, Any] | None
) -> dict[str, Any]:
    context: dict[str, Any] = {"kind": kind, "message": message}
    if extra:
        context.update(extra)
    return context


def agent_status_message(
    request: Request,
    kind: str,
    message: str,
    status_code: int = status.HTTP_200_OK,
    extra: dict[str, Any] | None = None,
) -> Response:
    """Render the agent edit form's `{kind, message}` status card."""
    return templates.TemplateResponse(
        request,
        "partials/agents/status_message.html",
        _status_context(kind, message, extra),
        status_code=status_code,
    )


def profile_status_message(
    request: Request,
    kind: str,
    message: str,
    status_code: int = status.HTTP_200_OK,
    extra: dict[str, Any] | None = None,
) -> Response:
    """Render the profile page's `{kind, message}` status card."""
    return templates.TemplateResponse(
        request,
        "partials/profile/status_message.html",
        _status_context(kind, message, extra),
        status_code=status_code,
    )


def job_status_oob_response(
    request: Request,
    current_user: AuthedUser,
    job: Any,
    message: str,
    toast_kind: str = "success",
) -> HTMLResponse:
    """Render the maintenance job_status partial into the OOB status slot + a toast."""
    partial_html = templates.get_template(
        "partials/maintenance/job_status_oob.html"
    ).render(
        **MaintenanceJobViewService.build_status_context(request, current_user, job)
    )
    return HTMLResponse(
        content=partial_html,
        status_code=200,
        headers={
            "HX-Trigger": hx_trigger(
                {
                    "showToast": {"message": message, "type": toast_kind},
                    "bulkActionComplete": None,
                }
            )
        },
    )


def bulk_oob_response(
    oob_context: dict[str, Any], message: str, toast_kind: str
) -> HTMLResponse:
    """Render the OOB-swap bulk-response template + HX-Trigger toast headers."""
    body = templates.get_template("partials/checks/bulk_oob_response.html").render(
        **oob_context
    )
    return HTMLResponse(
        content=body,
        status_code=200,
        headers={
            "HX-Trigger": hx_trigger(
                {
                    "showToast": {"message": message, "type": toast_kind},
                    "bulkActionComplete": None,
                }
            )
        },
    )


def bulk_check_response(
    request: Request,
    current_user: AuthedUser,
    result: BulkCheckCreateSummary | None,
    error: str | None,
    success_label: str,
) -> Response:
    """Render the bulk-check success/error partial after a JobBulkCheck call."""
    if error:
        return error_partial(
            request,
            current_user,
            error,
            status_code=404 if "not found" in error.lower() else 400,
        )
    assert result is not None
    message = f"✓ Created {result.created_count} {success_label}"
    if result.skipped_count > 0:
        message += f", skipped {result.skipped_count} existing"
    if result.refused_count > 0:
        message += f". Refused {result.refused_count}: {'; '.join(result.errors)}"
        if result.refused_count > len(result.errors):
            message += "; and others"
        if result.created_count == 0:
            return error_partial(request, current_user, message.removeprefix("✓ "))
    return templates.TemplateResponse(
        request,
        "partials/success_message.html",
        {"current_user": current_user, "message": message},
    )


async def render_log_row(
    request: Request,
    db: AsyncSession,
    current_user: AuthedUser,
    log_id: UUID,
    message: str,
) -> HTMLResponse:
    """Re-render a single notification log row partial with an HX-Trigger toast,
    its check's target as `current_user` may read it."""
    log = await NotificationLogsViewService.get_log_row_by_id(db, request, log_id)
    if log is None:
        raise HTTPException(status_code=404, detail="Notification log not found")
    return templates.TemplateResponse(
        request,
        "partials/notification_logs/log_row.html",
        {"request": request, "log": log, "current_user": current_user},
        headers={"HX-Trigger": hx_toast_trigger(message)},
    )


def public_status_content(context: dict[str, Any]) -> str:
    """The part of a public status page its refresh replaces, as HTML."""
    return templates.get_template("partials/status_page_public_content.html").render(
        context
    )


def draw_outage_list(context: dict[str, Any]) -> str:
    """The Outages page's list, which the page is drawn around and refreshed with."""
    return templates.get_template("partials/outages/outage_list.html").render(context)
