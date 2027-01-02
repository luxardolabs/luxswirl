"""
Users router - web UI for user management (admin only).

Renders HTML pages and HTMX partials for managing users.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.query_params import (
    ActiveFilter,
    PerPageFilter,
    SearchFilter,
    UserRoleFilter,
)
from app.core.rate_limit import limiter
from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.schemas.admin_page_schema import MAX_PAGE
from app.services.views.web_users_view_service import WebUsersViewService
from app.shared.logger import get_logger
from app.web.deps import AdminUserWeb
from app.web.hx_responses import hx_empty_with_toast, hx_toast_without_swap
from app.web.render import settings_error_partial
from app.web.templates import templates

logger = get_logger("luxswirl.web.routers.users")


router = APIRouter(prefix="/settings", tags=["Web UI - Users"])


@router.get(
    "/users", response_class=HTMLResponse, include_in_schema=False, name="users.index"
)
async def users_page(
    request: Request,
    user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: PerPageFilter = None,
    role: UserRoleFilter = None,
    is_active: ActiveFilter = None,
    search: SearchFilter = None,
) -> HTMLResponse:
    """User management page (admin only)."""
    enrich_span_from_user(user)
    context = await WebUsersViewService().build_users_page_context(
        db,
        request=request,
        current_user=user,
        page=page,
        per_page=per_page,
        role=role,
        is_active=is_active,
        search=search,
    )
    return templates.TemplateResponse(request, "pages/settings/users.html", context)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/users/partials/table",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="users.table",
)
async def users_table_partial(
    request: Request,
    user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    per_page: PerPageFilter = None,
    role: UserRoleFilter = None,
    is_active: ActiveFilter = None,
    search: SearchFilter = None,
) -> HTMLResponse:
    """HTMX partial: users table with filtering and pagination."""
    enrich_span_from_user(user)
    context = await WebUsersViewService().build_users_table_partial_context(
        db,
        request=request,
        current_user=user,
        page=page,
        per_page=per_page,
        role=role,
        is_active=is_active,
        search=search,
    )
    return templates.TemplateResponse(
        request, "partials/settings/users_table.html", context
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/users/create-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="users.new",
)
async def create_user_form(
    request: Request,
    user: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """
    HTMX partial - returns form for creating a new user.
    """
    enrich_span_from_user(user)
    context = await WebUsersViewService.build_user_create_form_context(
        db, request=request, user=user
    )
    return templates.TemplateResponse(
        request,
        "partials/settings/user_create_panel.html",
        context,
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/users/create",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="users.create",
)
async def create_user_submit(
    request: Request,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    role: Annotated[str, Form()] = "viewer",
    full_name: Annotated[str | None, Form()] = None,
    is_active: Annotated[bool, Form()] = False,
    must_change_password: Annotated[bool, Form()] = True,
) -> Response:
    """
    Handle create user form submission via HTMX.

    The form says each box's state, ticked or not. A request that leaves one out
    gets the safe reading: an inactive account, whose password must be changed.
    """
    enrich_span_from_user(admin)
    web_users = WebUsersViewService()

    new_user, error = await web_users.create_user(
        db,
        username=username,
        password=password,
        role=role,
        full_name=full_name,
        is_active=is_active,
        must_change_password=must_change_password,
        actor_id=admin.id,
        created_by=admin.username,
    )

    if error:
        return settings_error_partial(request, admin, error)

    assert new_user is not None
    logger.info(
        "Admin created user via web UI",
        extra={
            "actor_username": admin.username,
            "target_username": new_user.username,
            "target_user_id": str(new_user.id),
        },
    )

    # The page loads again, once: `HX-Refresh` beside this would cut that load off.
    return HTMLResponse(
        content="",
        status_code=200,
        headers={"HX-Trigger": "refreshPage"},
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/users/{user_id}/edit-form",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="users.edit",
)
async def edit_user_form(
    request: Request,
    user_id: UUID,
    admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """
    HTMX partial - returns form for editing a user.
    """
    enrich_span_from_user(admin)

    web_users = WebUsersViewService()

    try:
        context = await web_users.build_user_edit_panel_context(
            db, request=request, current_user=admin, user_id=user_id
        )

        if context is None:
            return settings_error_partial(
                request, admin, "User not found", status_code=404
            )

        return templates.TemplateResponse(
            request,
            "partials/settings/user_edit_panel.html",
            context,
        )

    except ValueError:
        return settings_error_partial(
            request, admin, "Invalid user ID", status_code=400
        )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/users/{user_id}/update",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="users.update",
)
async def update_user_submit(
    request: Request,
    user_id: UUID,
    role: Annotated[str, Form()],
    admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    full_name: Annotated[str | None, Form()] = None,
    is_active: Annotated[bool, Form()] = False,
    must_change_password: Annotated[bool | None, Form()] = None,
) -> Response:
    """
    Handle edit user form submission via HTMX.

    A request that does not say whether the password must be changed leaves that
    as it is: only the form's unticked box lifts it.
    """
    enrich_span_from_user(admin)

    web_users = WebUsersViewService()

    updated_user, error = await web_users.update_user(
        db,
        user_id,
        role=role,
        full_name=full_name,
        is_active=is_active,
        must_change_password=must_change_password,
        actor_id=admin.id,
    )

    if error:
        return settings_error_partial(request, admin, error)

    assert updated_user is not None
    logger.info(
        "Admin updated user via web UI",
        extra={
            "actor_username": admin.username,
            "target_username": updated_user.username,
            "target_user_id": str(updated_user.id),
        },
    )

    # The page loads again, once: `HX-Refresh` beside this would cut that load off.
    return HTMLResponse(
        content="",
        status_code=200,
        headers={"HX-Trigger": "refreshPage"},
    )


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post("/users/{user_id}/delete", include_in_schema=False, name="users.delete")
async def delete_user(
    user_id: UUID,
    admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """
    Delete user (admin only).
    """
    enrich_span_from_user(admin)

    web_users = WebUsersViewService()

    success, error = await web_users.delete_user(db, user_id, actor_id=admin.id)

    if error:
        return hx_toast_without_swap(error)

    logger.warning(
        "Admin deleted user via web UI",
        extra={
            "actor_username": admin.username,
            "target_user_id": str(user_id),
        },
    )

    # Empty body: the arm-then-fire button swaps the row out (hx-swap="outerHTML"),
    # and the toast is the confirmation.
    return hx_empty_with_toast("User deleted successfully")


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.post(
    "/users/{user_id}/reset-password",
    include_in_schema=False,
    name="users.reset_password",
)
@limiter.limit(settings.security.password_reset_rate_limit)
async def reset_user_password(
    request: Request,
    user_id: UUID,
    new_password: Annotated[str, Form()],
    admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    must_change: Annotated[bool, Form()] = True,
) -> Response:
    """
    Reset user password (admin only): the edit panel's form, answered with a toast
    or, in the panel, with why the password was refused. A request that does not
    say whether it must be changed at the next sign-in makes it so.
    """
    enrich_span_from_user(admin)

    web_users = WebUsersViewService()

    target_user, error = await web_users.reset_password(
        db, user_id, new_password, must_change, actor_id=admin.id
    )

    if error or target_user is None:
        return settings_error_partial(request, admin, error or "User not found")

    logger.warning(
        "Admin reset password for user via web UI",
        extra={
            "actor_username": admin.username,
            "target_username": target_user.username,
            "target_user_id": str(target_user.id),
        },
    )

    return hx_empty_with_toast(
        f"Password reset for {target_user.username}",
        extra_events={"closeSidePanel": None, "refreshPage": None},
    )


@router.post("/users/{user_id}/unlock", include_in_schema=False, name="users.unlock")
async def unlock_user(
    user_id: UUID,
    admin: AdminUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> HTMLResponse:
    """
    Unlock locked user account (admin only).
    """
    enrich_span_from_user(admin)

    web_users = WebUsersViewService()

    unlocked_user, error = await web_users.unlock_user(db, user_id, actor_id=admin.id)

    if error or unlocked_user is None:
        return hx_toast_without_swap(error or "User not found")

    logger.info(
        "Admin unlocked user via web UI",
        extra={
            "actor_username": admin.username,
            "target_username": unlocked_user.username,
            "target_user_id": str(unlocked_user.id),
        },
    )

    # The panel posts with hx-swap="none": close it and refresh the list.
    return hx_empty_with_toast(
        f"User {unlocked_user.username} unlocked",
        extra_events={"closeSidePanel": None, "refreshPage": None},
    )
