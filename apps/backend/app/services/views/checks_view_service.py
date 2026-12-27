"""
Checks service - provides check data for web UI.

This web service acts as an aggregation layer, delegating to core services
while providing web-specific functionality and data aggregation.
"""

import json
from collections.abc import Collection
from typing import Any, cast
from uuid import UUID

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_config import TYPE_FIELDS, UNSET_RUNS_AS, left_unset
from app.core.check_placement import names_agents_by
from app.core.check_target_validator import CheckTargetBlockedError
from app.core.exceptions import (
    AgentNotFoundException,
    CheckNotFoundException,
    ValidationException,
)
from app.core.query_params import split_csv
from app.core.shown_digest import shown_digest
from app.core.synthetic_guard import require_admin_actor
from app.core.synthetic_security import SyntheticSecurityError
from app.core.target_origin import reads_full_target
from app.models.enum_model import (
    UNADMITTED_AGENT_STATUSES,
    CheckType,
    HttpMethod,
    MaintenanceJobKind,
    UserRole,
    options_for,
)
from app.schemas.admin_check_schema import BULK_MAX
from app.schemas.auth_schema import AuthedUser
from app.schemas.check_assertion_schema import (
    AssertionRow,
    as_stored,
    require_assertions_bounded,
)
from app.schemas.check_bulk_form_schema import (
    BulkActionForm,
    BulkModifyForm,
    CheckSelectionForm,
)
from app.schemas.check_run_schema import CheckRunResponse
from app.schemas.check_schema import (
    DEFAULT_RETRY_INTERVAL_SECONDS,
    BulkCheckCreateRequest,
    CheckCreate,
    CheckUpdate,
    CheckView,
)
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.core.check_preview_core_service import CheckPreviewCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.check_run_core_service import CheckRunCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.views._check_form_urls import (
    build_alerts_page_url,
    build_check_create_urls,
    build_check_form_urls,
)
from app.services.views._check_run import asked_response
from app.services.views._job_status import build_job_status_context
from app.shared.logger import get_logger
from app.web.hx_responses import hx_close_panel_and_refresh, hx_empty_with_toast
from app.web.templates import templates

logger = get_logger("luxswirl.web.services.checks")


# Synthetic checks execute arbitrary Python (Playwright). Admin only.
_SYNTHETIC_ADMIN_DENIED = (
    "Admin access required: Synthetic checks execute arbitrary Python code and "
    "require administrator privileges. Please contact your administrator."
)
_SYNTHETIC_ADMIN_DENIED_UPDATE_SCRIPT = (
    "Admin access required: Updating synthetic check scripts requires "
    "administrator privileges. Please contact your administrator."
)

# The form's settings of any check type that a field left blank clears.
_CLEARED_WHEN_BLANK = (
    "tags",
    "depends_on_check_id",
    "resend_notification_after",
    "timeout_seconds",
    "retry_attempts",
    "retry_interval_seconds",
)

# The longest name a check takes, and what the clone form adds to its source's.
_MAX_NAME = 255
_CLONE = "-clone"

# What an edit or a clone reads from the form by itself; the rest it takes as is.
_READ_APART = (
    "agent_id",
    "alert_ids",
    "check_type",
    "display_name",
    "offered_global_ids",
    "port",
)


# What the create form posts beside the check itself.
_NOT_THE_CHECKS = ("agent_id", "alert_ids", "interval", "offered_global_ids")


# The types the form makes: a heartbeat has a form of its own.
_AGENT_TYPE_OPTIONS = [
    option
    for option in options_for(CheckType)
    if option["value"] != CheckType.HEARTBEAT
]


def _type_options(
    current_user: AuthedUser, check_type: str | None = None
) -> list[dict[str, str]]:
    """The types the reader may make: a synthetic check, which runs a script, is an
    admin's. `check_type` is the check's own, always listed."""
    return [
        option
        for option in _AGENT_TYPE_OPTIONS
        if option["value"] != CheckType.SYNTHETIC
        or current_user.role == UserRole.ADMIN
        or check_type == CheckType.SYNTHETIC
    ]


class ChecksViewService:
    """Service for checks page data aggregation."""

    @staticmethod
    async def get_form_defaults(
        db: AsyncSession, check: CheckView | None = None
    ) -> dict[str, Any]:
        """
        Get all defaults needed for check forms.

        Returns:
            Dict with check_defaults, alert_defaults, http_methods, what an agent
            uses for a setting a stored check has none of (unset_runs_as), and the
            Expected Status field's text: what `check` is judged by, or, for a new
            one, the default
        """
        check_defaults = await SettingsCoreService.get_check_defaults(db)
        alert_defaults = await SettingsCoreService.get_alert_defaults(db)

        if check is None:
            status_text = str(check_defaults.expected_status)
        else:
            status_text = ", ".join(check.accepted_statuses or []) or str(
                check.expected_status or UNSET_RUNS_AS["expected_status"]
            )
        return {
            "check_defaults": check_defaults,
            "alert_defaults": alert_defaults,
            "http_methods": [method.value for method in HttpMethod],
            "unset_runs_as": UNSET_RUNS_AS,
            "expected_status_text": status_text,
            **ChecksViewService._assertion_rows(check),
        }

    @staticmethod
    def _assertion_rows(check: CheckView | None) -> dict[str, Any]:
        """The rows of the form's two lists of assertions, the one of the check's type
        filled, and the row either adds."""
        rows = [AssertionRow.of(each) for each in (check and check.assertions) or ()]
        check_type = check.check_type if check else None
        return {
            "page_assertion_rows": rows if check_type == CheckType.HTTP else [],
            "query_assertion_rows": rows if check_type == CheckType.JSON else [],
            "new_assertion_row": AssertionRow(),
        }

    # ====================================================================
    # Web-specific aggregation methods (delegate to core services)
    # ====================================================================

    @staticmethod
    async def _alert_picker(
        db: AsyncSession, check_id: UUID | None = None
    ) -> dict[str, Any]:
        """The form's alerts and which of them are ticked: those on the check,
        or, for one not made yet, every global one."""
        return {
            "alerts": await AlertCoreService.list_alert_options(db),
            "assigned_alert_ids": await AlertCoreService.get_alert_ids_for_check(
                db, check_id
            )
            if check_id
            else await AlertCoreService.get_alert_ids_for_new_check(db),
        }

    @staticmethod
    async def get_check_create_form_data(db: AsyncSession) -> dict[str, Any]:
        """
        Get all data needed for check create form.

        Returns:
            Dict with agents, alerts, and assigned_alert_ids
        """
        return {
            "agents": await AgentCoreService.list_agent_options(db),
            **(await ChecksViewService._alert_picker(db)),
        }

    @staticmethod
    async def get_check_edit_form_data(
        db: AsyncSession, check_id: UUID
    ) -> dict[str, Any]:
        """
        Get all data needed for check edit form.

        Returns:
            Dict with check, whether its agent takes checks, alerts, and
            assigned_alert_ids
        """
        check = await CheckApiCoreService.get_check_view(
            db, check_id, include_script_code=True
        )
        return {
            "check": check,
            "owner_takes_checks": check.agent is not None
            and check.agent.approval_status not in UNADMITTED_AGENT_STATUSES,
            **(await ChecksViewService._alert_picker(db, check.id)),
        }

    @staticmethod
    async def get_check_clone_form_data(
        db: AsyncSession, check_id: UUID
    ) -> dict[str, Any]:
        """
        Get all data needed for check clone form.

        Returns:
            Dict with source_check, agents, alerts, and assigned_alert_ids
        """
        source_check = await CheckApiCoreService.get_check_view(db, check_id)
        return {
            "source_check": source_check,
            "agents": await AgentCoreService.list_agent_options(db),
            **(await ChecksViewService._alert_picker(db, source_check.id)),
        }

    @staticmethod
    def get_assignment_mode_text(assignment_mode: str) -> tuple[str, str]:
        """
        Get UI text for assignment mode.

        Args:
            assignment_mode: Assignment mode ("replicate" or "distribute")

        Returns:
            Tuple of (mode_title, mode_description)
        """
        if assignment_mode == "replicate":
            return (
                "Multi-Region Monitoring",
                "This check will run on EVERY agent that matches your selector",
            )
        elif assignment_mode == "distribute":
            return (
                "Load Distribution",
                "Checks will be evenly distributed among matching agents",
            )
        else:
            return ("", "")

    # ------------------------------------------------------------------
    # Form / partial context builders
    # ------------------------------------------------------------------

    @staticmethod
    async def build_assignment_mode_selector_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        assignment_mode: str,
        check_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        """HTMX selector partial. Returns None for manual mode (caller renders empty).

        A check made manual keeps the selector it had: the form of `check_id` shows
        it again. A new check, or one whose selector no rule reads, starts empty.
        """
        if assignment_mode == "manual":
            return None
        stored = None
        if check_id is not None:
            check = await CheckApiCoreService.get_check_view(db, check_id)
            stored = check.agent_selector
        names_by = names_agents_by(stored)
        available_tags = await AgentCoreService.list_agent_tags(db)
        mode_title, mode_description = ChecksViewService.get_assignment_mode_text(
            assignment_mode
        )
        return {
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "mode_title": mode_title,
            "mode_description": mode_description,
            "is_new_selector": names_by is None,
            "stored_selector": stored if names_by else None,
            "selector_names_by": names_by,
            "available_tags": available_tags,
        }

    @staticmethod
    async def build_create_form_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """Empty 'new check' form context."""
        form_data = await ChecksViewService.get_check_create_form_data(db)
        return {
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "create_urls": build_check_create_urls(request),
            "check": None,
            # The panel is one template in three modes; it branches on this, so
            # every context must name its mode (fw.jinja_strict_undefined).
            "mode": "create",
            "assigned_alert_ids": form_data["assigned_alert_ids"],
            "agents": form_data["agents"],
            "alerts": form_data["alerts"],
            "available_check_tags": await CheckCoreService.get_all_check_tags(db),
            "available_tags": await AgentCoreService.list_agent_tags(db),
            "eligible_parent_checks": await CheckDependencyCoreService.list_eligible_parent_rows(
                db
            ),
            "check_type_options": _type_options(current_user),
            **(await ChecksViewService.get_form_defaults(db)),
        }

    @staticmethod
    async def build_edit_form_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, check_id: UUID
    ) -> dict[str, Any]:
        """Populated edit form context (raises CheckNotFoundException)."""
        form_data = await ChecksViewService.get_check_edit_form_data(db, check_id)
        check = form_data["check"]
        mode_title, mode_description = ChecksViewService.get_assignment_mode_text(
            check.assignment_mode
        )
        return {
            "form_urls": build_check_form_urls(request, check_id),
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "create_urls": build_check_create_urls(request),
            "check": check,
            "mode": "edit",
            "owner_takes_checks": form_data["owner_takes_checks"],
            "alerts": form_data["alerts"],
            "assigned_alert_ids": form_data["assigned_alert_ids"],
            "available_check_tags": await CheckCoreService.get_all_check_tags(db),
            "available_tags": await AgentCoreService.list_agent_tags(db),
            "eligible_parent_checks": await CheckDependencyCoreService.list_eligible_parent_rows(
                db, exclude_check_id=check.id
            ),
            "mode_title": mode_title,
            "mode_description": mode_description,
            "is_new_selector": False,
            "stored_selector": check.agent_selector,
            "selector_names_by": names_agents_by(check.agent_selector),
            "check_type_options": _type_options(current_user, check.check_type),
            **(await ChecksViewService.get_form_defaults(db, check)),
        }

    @staticmethod
    async def build_clone_form_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, check_id: UUID
    ) -> dict[str, Any]:
        """Populated clone form context (raises CheckNotFoundException)."""
        form_data = await ChecksViewService.get_check_clone_form_data(db, check_id)
        check = form_data["source_check"]
        return {
            "form_urls": build_check_form_urls(request, check_id),
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "create_urls": build_check_create_urls(request),
            "check": check,
            "agents": form_data["agents"],
            "alerts": form_data["alerts"],
            "assigned_alert_ids": form_data["assigned_alert_ids"],
            "available_check_tags": await CheckCoreService.get_all_check_tags(db),
            "available_tags": await AgentCoreService.list_agent_tags(db),
            "eligible_parent_checks": await CheckDependencyCoreService.list_eligible_parent_rows(
                db
            ),
            "mode": "clone",
            "mode_title": "Clone Check",
            "mode_description": f"Cloning from: {check.display_name} — All fields editable",
            "is_new_selector": False,
            "stored_selector": check.agent_selector,
            "selector_names_by": names_agents_by(check.agent_selector),
            # A name the agent has free, so the form as suggested is taken.
            "suggested_name": await CheckCoreService.free_name(
                db,
                check.agent_id,
                f"{check.display_name[: _MAX_NAME - len(_CLONE)]}{_CLONE}",
            ),
            "check_type_options": _type_options(current_user, check.check_type),
            **(await ChecksViewService.get_form_defaults(db, check)),
        }

    @staticmethod
    def build_error_partial_context(
        request: Request, current_user: AuthedUser, error: str
    ) -> dict[str, Any]:
        """Common error-partial context."""
        return {
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "error": error,
        }

    # ------------------------------------------------------------------
    # Rendered responses — the view owns presentation; routers just return
    # these (no render helpers or template selection in the router).
    # ------------------------------------------------------------------

    @staticmethod
    def error_response(
        request: Request, current_user: AuthedUser, error: str, status_code: int
    ) -> Response:
        """Render the error-message partial as a response."""
        return templates.TemplateResponse(
            request,
            "partials/error_message.html",
            ChecksViewService.build_error_partial_context(request, current_user, error),
            status_code=status_code,
        )

    @staticmethod
    def close_panel_response() -> Response:
        """'Mutation succeeded — close panel + refresh page' HTMX response."""
        return hx_close_panel_and_refresh()

    @staticmethod
    def job_status_response(
        request: Request, current_user: AuthedUser, job: MaintenanceJobResponse
    ) -> Response:
        """Render the maintenance-job polling partial for the side panel."""
        return templates.TemplateResponse(
            request,
            "partials/maintenance/job_status.html",
            build_job_status_context(request, current_user, job),
        )

    @staticmethod
    def build_toggle_button_context(
        request: Request, check_id: UUID, enabled: bool
    ) -> dict[str, Any]:
        """Context for the toggle-button partial."""
        return {
            "check_id": check_id,
            "enabled": enabled,
            # .path, not str(): url_for returns an absolute url from the
            # request's scheme/host, which behind TLS-terminating nginx can emit
            # http:// into an https:// page.
            "toggle_url": request.url_for("checks.toggle", check_id=check_id).path,
        }

    @staticmethod
    def assert_synthetic_admin_create(
        check_type: str, current_user: AuthedUser
    ) -> str | None:
        """Return error message if user can't create a synthetic check, else None."""
        if check_type == "synthetic" and current_user.role != "admin":
            logger.warning(
                "User attempted to create synthetic check without admin privileges",
                extra={
                    "username": current_user.username,
                    "role": current_user.role,
                },
            )
            return _SYNTHETIC_ADMIN_DENIED
        return None

    @staticmethod
    def assert_synthetic_admin_update(
        new_check_type: str,
        existing_check_type: str,
        script_code: str | None,
        current_user: AuthedUser,
    ) -> str | None:
        """Return error message if user can't update to/within a synthetic check."""
        if new_check_type == "synthetic" and current_user.role != "admin":
            logger.warning(
                "User attempted to update to synthetic check without admin privileges",
                extra={
                    "username": current_user.username,
                    "role": current_user.role,
                },
            )
            return _SYNTHETIC_ADMIN_DENIED
        if (
            existing_check_type == "synthetic"
            and script_code
            and current_user.role != "admin"
        ):
            logger.warning(
                "User attempted to update synthetic check script without admin privileges",
                extra={
                    "username": current_user.username,
                    "role": current_user.role,
                },
            )
            return _SYNTHETIC_ADMIN_DENIED_UPDATE_SCRIPT
        return None

    # ------------------------------------------------------------------
    # Mutation orchestrators (full form → schema → core).
    # Router calls one of these per endpoint; no further logic in router.
    # Each returns (kind, error_message, http_status).
    #   kind ∈ {"ok", "error"}
    #   error_message is None on success
    #   http_status is the suggested response status
    # ------------------------------------------------------------------

    @staticmethod
    async def handle_create_check_form(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        form_kwargs: dict[str, Any],
    ) -> Response:
        """
        Orchestrate POST /checks/create. Branches into bulk import or single
        check create based on `check_type`. Synthetic checks require admin.
        """
        check_type = form_kwargs["check_type"]
        denial = ChecksViewService.assert_synthetic_admin_create(
            check_type, current_user
        )
        if denial is not None:
            return ChecksViewService.error_response(request, current_user, denial, 403)

        try:
            if check_type == "http-bulk":
                return await ChecksViewService._enqueue_bulk_create(
                    db, request, current_user, form_kwargs
                )

            # Single check
            resolved = await AgentCoreService.resolve_for_assignment(
                db, form_kwargs["agent_id"], form_kwargs["assignment_mode"]
            )
            resolved_id = resolved.id
            check_data = ChecksViewService._create_data(form_kwargs)
            await CheckCoreService.create_check_with_alerts(
                db,
                resolved_id,
                check_data,
                form_kwargs.get("alert_ids", []),
                offered_global_ids=form_kwargs.get("offered_global_ids", []),
                actor_is_admin=current_user.role == "admin",
            )
            logger.info(
                "Created check with alert assignments",
                extra={
                    "agent_id": str(resolved_id),
                    "display_name": form_kwargs["display_name"],
                    "alert_count": len(form_kwargs.get("alert_ids", [])),
                },
            )
            return ChecksViewService.close_panel_response()

        except SyntheticSecurityError as e:
            logger.exception("Synthetic check security validation failed")
            return ChecksViewService.error_response(
                request, current_user, f"Security Validation Failed\n\n{e}", 400
            )
        except CheckTargetBlockedError as e:
            logger.warning("Check target blocked by SSRF protection", exc_info=True)
            return ChecksViewService.error_response(
                request, current_user, f"Target Blocked\n\n{e}", 400
            )
        except AgentNotFoundException as e:
            return ChecksViewService.error_response(request, current_user, str(e), 404)

    @staticmethod
    def _create_data(form_kwargs: dict[str, Any]) -> CheckCreate:
        """The check the create form asks for."""
        return ChecksViewService.transform_form_data(
            interval=form_kwargs["interval"],
            **{n: v for n, v in form_kwargs.items() if n not in _NOT_THE_CHECKS},
        )

    @staticmethod
    async def handle_test_check_form(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        form_kwargs: dict[str, Any],
        *,
        shown_id: UUID | None = None,
    ) -> Response:
        """Try the check the form holds, saving nothing: on the agent it names, or
        for an edit on that of the check it shows (`shown_id`, a clone's source too),
        which it does not. A form with no name yet can be tried: nothing reads it."""
        name = (form_kwargs["display_name"] or "").strip() or "test"

        async def ask() -> CheckRunResponse:
            tried = {**form_kwargs, "display_name": name}
            if shown_id is not None:
                shown = await CheckApiCoreService.get_check_view(
                    db, shown_id, include_script_code=True
                )
                tried = ChecksViewService._as_shown(tried, shown)
                tried.setdefault("agent_id", shown.agent_id)
                # The clone form shows no script: a clone takes its source's.
                tried["script_code"] = tried["script_code"] or shown.script_code
                # Left blank, a saved check has none, and runs at the agent's own.
                tried["timeout_seconds"] = tried["timeout_seconds"] or str(
                    UNSET_RUNS_AS["timeout_seconds"]
                )
            return await CheckRunCoreService.ask_to_test(
                db,
                tried["agent_id"],
                ChecksViewService._create_data(tried),
                asker_id=current_user.id,
                actor_is_admin=current_user.role == UserRole.ADMIN,
                token_id=None,
            )

        return await asked_response(request, current_user, ask)

    @staticmethod
    async def _enqueue_bulk_create(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        form_kwargs: dict[str, Any],
    ) -> Response:
        """The create form's bulk-URL mode: one check per URL, made in the background.

        Bulk URL creates can be 100+ inserts, so the request only commits the
        intent and returns the job's polling partial.
        """
        form_data = await request.form()
        bulk_item_urls = [str(i) for i in form_data.getlist("bulk_item_url")]
        bulk_item_names = [str(i) for i in form_data.getlist("bulk_item_name")]
        if not bulk_item_urls:
            return ChecksViewService.error_response(
                request, current_user, "No URLs provided for bulk import", 400
            )
        bulk_requests = ChecksViewService.build_bulk_requests(
            bulk_item_urls,
            bulk_item_names,
            form_kwargs["interval"],
            form_kwargs["enabled"],
            form_kwargs.get("tags"),
            form_kwargs.get("expected_status"),
            form_kwargs.get("http_method"),
            form_kwargs.get("verify_ssl", True),
            form_kwargs.get("timeout_seconds", ""),
            form_kwargs.get("retry_attempts", ""),
            form_kwargs.get("retry_interval_seconds", ""),
            form_kwargs.get("resend_notification_after", ""),
            accepted_statuses=form_kwargs.get("accepted_statuses"),
            assertions=form_kwargs.get("assertions"),
            keep_failed_answer=form_kwargs.get("keep_failed_answer"),
        )
        try:
            job = await CheckTransferCoreService.enqueue_bulk_create(
                db,
                current_user.id,
                form_kwargs["agent_id"],
                bulk_requests,
                list(form_kwargs.get("alert_ids", [])),
                offered_global_ids=form_kwargs.get("offered_global_ids", []),
            )
        except AgentNotFoundException as e:
            return ChecksViewService.error_response(request, current_user, str(e), 404)
        except ValidationException as e:
            return ChecksViewService.error_response(
                request, current_user, e.message, 400
            )
        return ChecksViewService.job_status_response(request, current_user, job)

    @staticmethod
    def _as_shown(form_kwargs: dict[str, Any], shown: CheckView) -> dict[str, Any]:
        """The form's fields, each assertion nobody changed as the check `shown` has
        it: a browser posts every line break one way."""
        asserted = form_kwargs.get("assertions")
        return {
            **form_kwargs,
            "assertions": asserted and as_stored(asserted, shown.assertions),
        }

    @staticmethod
    async def _form_changes(
        request: Request,
        form_kwargs: dict[str, Any],
        *,
        display_name: str | None,
        check_type: str | None,
        shown: CheckView,
    ) -> CheckUpdate:
        """What the edit or the clone form of the check `shown` asks for: every field
        it shows, and the settings it was sent blank. `check_type` is None when the
        type stays."""
        shown_type = form_kwargs["check_type"]
        form_kwargs = ChecksViewService._as_shown(form_kwargs, shown)
        return ChecksViewService.transform_form_data_for_update(
            display_name=display_name,
            check_type=check_type,
            # Every panel can post the DNS panel's port, whatever its type.
            port=form_kwargs.get("port") if shown_type == CheckType.DNS else None,
            cleared=await ChecksViewService.cleared_fields(request, shown_type),
            **{n: v for n, v in form_kwargs.items() if n not in _READ_APART},
        )

    @staticmethod
    async def handle_update_check_form(
        db: AsyncSession,
        request: Request,
        check_id: UUID,
        current_user: AuthedUser,
        form_kwargs: dict[str, Any],
    ) -> Response:
        """Orchestrate POST /checks/{id}/update. Synthetic admin gate, transform, update."""
        try:
            check = await CheckApiCoreService.get_check_view(db, check_id)
            denial = ChecksViewService.assert_synthetic_admin_update(
                form_kwargs["check_type"],
                check.check_type,
                form_kwargs.get("script_code"),
                current_user,
            )
            if denial is not None:
                return ChecksViewService.error_response(
                    request, current_user, denial, 403
                )

            # The form posts the name back as it is: one left unchanged is not
            # sent, so a check stored with a name the input now refuses is
            # still edited.
            check_type = form_kwargs["check_type"]
            sent_name = (form_kwargs.get("display_name") or "").strip() or None
            update_data = await ChecksViewService._form_changes(
                request,
                form_kwargs,
                display_name=None if sent_name == check.display_name else sent_name,
                check_type=None if check_type == check.check_type else check_type,
                shown=check,
            )
            update_data = left_unset(update_data, check)
            await CheckCoreService.update_check_with_alerts(
                db,
                check.id,
                update_data,
                form_kwargs.get("alert_ids", []),
                offered_global_ids=form_kwargs.get("offered_global_ids", []),
                actor_is_admin=current_user.role == "admin",
            )
            logger.info(
                "Updated check with alert assignments",
                extra={
                    "agent_id": str(check.agent_id),
                    "display_name": check.display_name,
                    "alert_count": len(form_kwargs.get("alert_ids", [])),
                },
            )
            return ChecksViewService.close_panel_response()

        except CheckNotFoundException as e:
            logger.exception("Check not found")
            return ChecksViewService.error_response(request, current_user, str(e), 404)
        except SyntheticSecurityError as e:
            logger.exception("Synthetic check security validation failed")
            return ChecksViewService.error_response(
                request, current_user, f"Security Validation Failed\n\n{e}", 400
            )
        except CheckTargetBlockedError as e:
            logger.warning("Check target blocked by SSRF protection", exc_info=True)
            return ChecksViewService.error_response(
                request, current_user, f"Target Blocked\n\n{e}", 400
            )

    @staticmethod
    async def handle_clone_check_form(
        db: AsyncSession,
        request: Request,
        source_check_id: UUID,
        current_user: AuthedUser,
        form_kwargs: dict[str, Any],
    ) -> Response:
        """Orchestrate POST /checks/{id}/clone."""
        try:
            source_check = await CheckApiCoreService.get_check_view(db, source_check_id)

            try:
                target_agent = await AgentCoreService.resolve_for_assignment(
                    db, form_kwargs["agent_id"], form_kwargs["assignment_mode"]
                )
                resolved_id = target_agent.id
            except AgentNotFoundException as e:
                return ChecksViewService.error_response(
                    request, current_user, str(e), 404
                )

            display_name = form_kwargs["display_name"]
            if not display_name or not display_name.strip():
                return ChecksViewService.error_response(
                    request, current_user, "Display name is required", 400
                )

            logger.info(
                "Clone form received script_code",
                extra={"script_code_length": len(form_kwargs.get("script_code") or "")},
            )
            overrides = await ChecksViewService._form_changes(
                request,
                form_kwargs,
                display_name=display_name.strip(),
                check_type=form_kwargs["check_type"],
                shown=source_check,
            )
            if (
                "timeout_seconds" in overrides.model_fields_set
                and overrides.timeout_seconds is None
            ):
                # A clone is made with one: left blank, what a check with none runs at.
                overrides.timeout_seconds = int(UNSET_RUNS_AS["timeout_seconds"])
            cloned_check = await CheckCoreService.clone_check_with_alerts(
                db,
                source_check_id=source_check_id,
                target_agent_id=resolved_id,
                overrides=overrides,
                alert_ids=form_kwargs.get("alert_ids", []),
                offered_global_ids=form_kwargs.get("offered_global_ids", []),
                actor_is_admin=current_user.role == "admin",
            )
            logger.info(
                "Cloned check",
                extra={
                    "source_check_name": source_check.fully_qualified_name,
                    "target_agent_name": target_agent.agent_name,
                    "cloned_check_name": cloned_check.display_name,
                    "cloned_check_id": str(cloned_check.id),
                },
            )
            return ChecksViewService.close_panel_response()

        except CheckNotFoundException as e:
            logger.exception("Check not found")
            return ChecksViewService.error_response(request, current_user, str(e), 404)

    @staticmethod
    async def toggle_check_handler(
        db: AsyncSession, request: Request, check_id: UUID, current_user: AuthedUser
    ) -> dict[str, Any]:
        """Toggle enabled flag, return context for the toggle-button partial."""
        check = await CheckApiCoreService.get_check_view(db, check_id)
        updated_check = await CheckCoreService.update_check_with_alerts(
            db,
            check.id,
            CheckUpdate(enabled=not check.enabled),
            actor_is_admin=current_user.role == UserRole.ADMIN,
        )
        logger.info(
            "Toggled check",
            extra={
                "agent_id": str(check.agent_id),
                "display_name": check.display_name,
                "enabled": updated_check.enabled,
            },
        )
        return ChecksViewService.build_toggle_button_context(
            request, check_id, updated_check.enabled
        )

    @staticmethod
    async def enqueue_check_delete(
        db: AsyncSession, request: Request, current_user: AuthedUser, check_id: UUID
    ) -> Response:
        """Enqueue a background delete for a single check, returning the response.

        A check delete cascades all of its check_results — a TimescaleDB
        hypertable, potentially millions of rows — so the cascade runs in the
        maintenance worker, not the web request (mirrors the bulk path).
        """
        try:
            check = await CheckApiCoreService.get_check_view(db, check_id)
            # The job would spare it: refused here, so nobody is told it is queued.
            if check.check_type == CheckType.SYNTHETIC:
                require_admin_actor(actor_is_admin=current_user.role == UserRole.ADMIN)
            job = await MaintenanceJobCoreService.enqueue(
                db,
                kind=MaintenanceJobKind.BULK_CHECK_DELETE,
                target_id=None,
                params={"check_ids": [str(check.id)]},
                owner_id=current_user.id,
                actor_is_admin=current_user.role == UserRole.ADMIN,
            )
            logger.info(
                "Enqueued single check delete",
                extra={"check_id": str(check.id), "job_id": str(job.id)},
            )
            return hx_empty_with_toast(
                "Check deletion queued",
                extra_events={"closeSidePanel": {}, "refreshPage": {}},
            )
        except CheckNotFoundException as e:
            logger.exception("Check not found")
            return ChecksViewService.error_response(request, current_user, str(e), 404)

    # ------------------------------------------------------------------
    # Bulk operations + their OOB-swap context builders
    # ------------------------------------------------------------------

    @staticmethod
    async def _selected_ids(
        db: AsyncSession, selection: CheckSelectionForm, current_user: AuthedUser
    ) -> list[UUID]:
        """The checks a bulk action acts on: the ones ticked, or, for "Select
        all", every check the page lists for this user under its filters, read by
        the page's own query.

        Raises:
            ValidationException: Nothing is selected, more checks than one
                action takes are, or the page counted other checks than match
                now. Nothing is to be changed or queued.
        """
        if selection.select_all:
            ids = await CheckResultCoreService.filtered_check_ids(
                db,
                agent_id=selection.filter_agent_id,
                check_type=selection.filter_check_type,
                status=selection.filter_status,
                tags=split_csv(selection.filter_tags),
                search=selection.filter_search,
                search_full_target=reads_full_target(current_user.role),
            )
            if len(ids) != selection.expected_count:
                shown = (
                    "no count"
                    if selection.expected_count is None
                    else f"{selection.expected_count:,} matching check(s)"
                )
                raise ValidationException(
                    f"The page showed {shown} and {len(ids):,} match now, so nothing "
                    "was changed. Reload the page and select them again."
                )
            if (
                len(ids) <= BULK_MAX
                and shown_digest(map(str, ids)) != selection.expected_digest
            ):
                raise ValidationException(
                    "The list changed since the page showed it: as many checks "
                    "match, but not the same ones, so nothing was changed. Reload "
                    "the page, look again and select them again."
                )
        else:
            ids = list(dict.fromkeys(selection.check_ids))
        if not ids:
            raise ValidationException("Select at least one check")
        if len(ids) > BULK_MAX:
            raise ValidationException(
                f"One bulk action takes at most {BULK_MAX:,} checks and {len(ids):,} "
                "are selected, so nothing was changed. Narrow the filters."
            )
        return ids

    @staticmethod
    async def enqueue_bulk_check_action(
        db: AsyncSession, form: BulkActionForm, current_user: AuthedUser
    ) -> tuple[MaintenanceJobResponse, str]:
        """Enqueue the maintenance job for a bulk delete, enable or disable.

        Returns the job and the toast that announces it.

        Raises:
            ValidationException: See `_selected_ids`; nothing is queued.
        """
        ids = await ChecksViewService._selected_ids(db, form, current_user)
        params: dict[str, Any] = {"check_ids": [str(c) for c in ids]}
        if form.action == "delete":
            kind, verb = MaintenanceJobKind.BULK_CHECK_DELETE, "Deleting"
        else:
            kind = MaintenanceJobKind.BULK_CHECK_TOGGLE
            params["action"] = form.action
            verb = "Enabling" if form.action == "enable" else "Disabling"
        job = await MaintenanceJobCoreService.enqueue(
            db,
            kind=kind,
            target_id=None,
            params=params,
            owner_id=current_user.id,
            actor_is_admin=current_user.role == UserRole.ADMIN,
        )
        return job, f"{verb} {len(ids)} check(s) in background…"

    @staticmethod
    async def build_bulk_delete_impact_context(
        db: AsyncSession,
        request: Request,
        form: BulkActionForm,
        current_user: AuthedUser,
    ) -> dict[str, Any]:
        """What a delete of the selection does, for its confirming click.

        Raises:
            ValidationException: See `_selected_ids`.
        """
        ids = await ChecksViewService._selected_ids(db, form, current_user)
        is_admin = current_user.role == UserRole.ADMIN
        deleted, spared = await CheckDependencyCoreService.counted_by_delete(
            db, ids, actor_is_admin=is_admin
        )
        return {
            "request": request,
            "current_user": current_user,
            "check_count": deleted,
            "spared_count": spared,
            "on_delete": await CheckDependencyCoreService.told_delete(
                db, check_ids=ids, actor_is_admin=is_admin
            ),
        }

    @staticmethod
    async def enqueue_bulk_modify(
        db: AsyncSession, form: BulkModifyForm, current_user: AuthedUser
    ) -> tuple[MaintenanceJobResponse, int]:
        """Resolve selection + enqueue bulk_check_modify job.

        Returns (MaintenanceJobResponse, resolved_count).

        Raises:
            ValidationException: The target agent takes no checks, or see
                `_selected_ids`; nothing queued.
            NotFoundException: There is no such agent or alert; nothing queued.
        """
        if form.agent_id is not None:
            await CheckCoreService.get_admitted_agent(db, form.agent_id)
        if form.alert_id is not None:
            await AlertCoreService.get_alert_by_id(db, form.alert_id)
        ids = await ChecksViewService._selected_ids(db, form, current_user)
        job = await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.BULK_CHECK_MODIFY,
            target_id=None,
            params={
                "check_ids": [str(c) for c in ids],
                "update_fields": form.update_fields().model_dump(exclude_unset=True),
                "new_agent_id": str(form.agent_id) if form.agent_id else None,
                "alert_id": str(form.alert_id) if form.alert_id else None,
            },
            owner_id=current_user.id,
            actor_is_admin=current_user.role == UserRole.ADMIN,
        )
        return job, len(ids)

    @staticmethod
    async def execute_bulk_action(
        db: AsyncSession, form: BulkActionForm, current_user: AuthedUser
    ) -> tuple[str, str]:
        """
        Run a synchronous bulk enable/disable and return (message, toast_kind).

        Only enable/disable run here: a delete cascades through results, so the
        router enqueues it (enqueue_bulk_check_action) and it never reaches this.
        toast_kind ∈ {"success", "warning"} — warning if any failures.
        Router calls StatusViewService separately to build the OOB-swap context.

        Raises:
            ValidationException: See `_selected_ids`; nothing is changed.
        """
        ids = await ChecksViewService._selected_ids(db, form, current_user)
        logger.info(
            "Bulk action requested",
            extra={"action": form.action, "check_count": len(ids)},
        )

        enabled = form.action == "enable"
        result = await CheckCoreService.bulk_set_enabled(
            db,
            ids,
            enabled=enabled,
            actor_is_admin=current_user.role == UserRole.ADMIN,
        )
        logger.info(
            "Bulk action complete",
            extra={
                "success_count": result["success_count"],
                "failure_count": result["failure_count"],
            },
        )

        count = result["success_count"]
        message = f"{'Enabled' if enabled else 'Disabled'} {count} check{'s' if count != 1 else ''}"
        if result["failure_count"] > 0:
            message += f" ({result['failure_count']} failed)"
        return message, "success" if result["failure_count"] == 0 else "warning"

    @staticmethod
    async def build_bulk_preview_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        bulk_urls: str,
    ) -> dict[str, Any] | None:
        """Bulk preview partial context. Returns None if no URLs given."""
        url_list = [url.strip() for url in bulk_urls.split("\n") if url.strip()]
        if not url_list:
            return None
        previews = await CheckPreviewCoreService.bulk_preview_checks(db, url_list)
        return {
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "previews": previews,
        }

    @staticmethod
    def parse_tags(tags: list[str] | None) -> list[str] | None:
        """
        The tags the form posted, one a field.

        Args:
            tags: The posted fields; one blank field means no tags

        Returns:
            List of trimmed tags or None if empty
        """
        return [t.strip() for t in tags or () if t.strip()] or None

    @staticmethod
    def parse_optional_int(value: str | None) -> int | None:
        """
        Parse optional integer from form string.

        Args:
            value: String value from form (may be empty)

        Returns:
            Parsed integer or None if empty/invalid
        """
        if not value:
            return None
        try:
            return int(value)
        except ValueError, TypeError:
            return None

    @staticmethod
    def parse_agent_selector(agent_selector: str | None) -> dict[str, Any] | None:
        """
        Parse agent selector JSON string.

        Args:
            agent_selector: JSON string from form

        Returns:
            Parsed dict or None if empty/invalid
        """
        if not agent_selector:
            return None
        try:
            return cast(dict[str, str] | None, json.loads(agent_selector))
        except json.JSONDecodeError:
            logger.warning(
                "Invalid agent_selector JSON",
                extra={"agent_selector": agent_selector},
            )
            return None

    @staticmethod
    def transform_form_data(
        display_name: str,
        check_type: str,
        target: str,
        enabled: bool,
        interval: int,
        tags: list[str] | None = None,
        # HTTP fields
        http_method: str | None = None,
        expected_status: int | None = None,
        accepted_statuses: list[str] | None = None,
        assertions: list[dict[str, Any]] | None = None,
        keep_failed_answer: bool | None = None,
        # JSON fields
        json_path: str | None = None,
        expected_value: str | None = None,
        # Synthetic fields
        script_code: str | None = None,
        # DNS fields
        record_type: str | None = None,
        nameserver: str | None = None,
        port: str | None = None,
        expect_value: str | None = None,
        # Database fields
        connection_string: str | None = None,
        query: str | None = None,
        # Assignment fields
        assignment_mode: str = "manual",
        agent_selector: str | None = None,
        # Advanced settings
        description: str | None = None,
        timeout_seconds: str | None = None,
        verify_ssl: bool = True,
        retry_attempts: str | None = None,
        retry_interval_seconds: str | None = None,
        resend_notification_after: str | None = None,
        depends_on_check_id: UUID | None = None,
    ) -> CheckCreate:
        """
        Transform web form data into CheckCreate schema.

        Handles all parsing, type conversion, and validation of form data.
        This eliminates duplicated transformation logic across endpoints.

        Args:
            display_name: Check display name
            check_type: Check type (http, dns, mysql, etc.)
            target: Check target (URL, hostname, etc.)
            enabled: Whether check is enabled
            interval: Check interval in seconds
            tags: The tags, one an item
            ... (all other form fields)

        Returns:
            CheckCreate schema ready for service layer
        """
        # Parse complex fields
        tags_list = ChecksViewService.parse_tags(tags)
        agent_selector_dict = ChecksViewService.parse_agent_selector(agent_selector)

        # Parse optional integers
        timeout_seconds_int = ChecksViewService.parse_optional_int(timeout_seconds)
        retry_attempts_int = ChecksViewService.parse_optional_int(retry_attempts)
        retry_interval_seconds_int = ChecksViewService.parse_optional_int(
            retry_interval_seconds
        )
        resend_notification_after_int = ChecksViewService.parse_optional_int(
            resend_notification_after
        )
        port_int = ChecksViewService.parse_optional_int(port)

        # Build kwargs - only include retry_interval_seconds if provided
        # (it has a default in schema, passing None breaks Pydantic validation)
        kwargs: dict[str, Any] = {
            "display_name": display_name,
            "check_type": check_type,
            "target": target,
            "enabled": enabled,
            "interval_seconds": interval,
            "http_method": http_method,
            "expected_status": expected_status,
            "accepted_statuses": accepted_statuses,
            "assertions": assertions,
            "keep_failed_answer": keep_failed_answer,
            "json_path": json_path,
            "expected_value": expected_value,
            "script_code": script_code if script_code else None,
            "tags": tags_list,
            "assignment_mode": assignment_mode,
            "agent_selector": agent_selector_dict,
            # DNS-specific fields
            "record_type": record_type,
            "nameserver": nameserver,
            # Every panel posts the DNS panel's port, hidden or not.
            "port": port_int if check_type == CheckType.DNS else None,
            "expect_value": expect_value,
            # Database check fields (MySQL/Postgres)
            "connection_string": connection_string,
            "query": query,
            # Advanced settings
            "description": description if description else None,
            "timeout_seconds": timeout_seconds_int,
            "verify_ssl": verify_ssl,
            "retry_attempts": retry_attempts_int,
            "resend_notification_after": resend_notification_after_int,
            "depends_on_check_id": depends_on_check_id,
        }

        # Only pass retry_interval_seconds if not None (has schema default of 30)
        if retry_interval_seconds_int is not None:
            kwargs["retry_interval_seconds"] = retry_interval_seconds_int

        return CheckCreate(**kwargs)

    @staticmethod
    async def cleared_fields(request: Request, check_type: str) -> set[str]:
        """The settings a check of `check_type` has that the form sent blank. A
        blank field reads as one not sent once it is parsed, and one not sent
        keeps the check's value, so this reads the form as posted."""
        form = await request.form()
        blank = {
            field
            for field in (*TYPE_FIELDS.get(check_type, ()), *_CLEARED_WHEN_BLANK)
            if form.get(field) == ""
        }
        if form.getlist("assertion_op"):
            # Each assertion has a row; the blank field says there are no others.
            blank.discard("assertions")
        # The one Expected Status field holds either rule.
        return blank | ({"accepted_statuses"} if "expected_status" in blank else set())

    @staticmethod
    def transform_form_data_for_update(
        display_name: str | None = None,
        target: str | None = None,
        enabled: bool | None = None,
        interval: int | None = None,
        tags: list[str] | None = None,
        # HTTP fields
        http_method: str | None = None,
        expected_status: int | None = None,
        accepted_statuses: list[str] | None = None,
        assertions: list[dict[str, Any]] | None = None,
        keep_failed_answer: bool | None = None,
        # JSON fields
        json_path: str | None = None,
        expected_value: str | None = None,
        # Synthetic fields
        script_code: str | None = None,
        # DNS fields
        record_type: str | None = None,
        nameserver: str | None = None,
        port: str | None = None,
        expect_value: str | None = None,
        # Database fields
        connection_string: str | None = None,
        query: str | None = None,
        # Assignment fields
        assignment_mode: str | None = None,
        agent_selector: str | None = None,
        # Advanced settings
        description: str | None = None,
        timeout_seconds: str | None = None,
        verify_ssl: bool | None = None,
        retry_attempts: str | None = None,
        retry_interval_seconds: str | None = None,
        resend_notification_after: str | None = None,
        depends_on_check_id: UUID | None = None,
        check_type: str | None = None,
        cleared: Collection[str] = (),
    ) -> CheckUpdate:
        """
        Transform web form data into CheckUpdate schema.

        Similar to transform_form_data but for updates (all fields optional).

        Args:
            ... (all form fields, all optional)
            check_type: The type the check changes to, when it changes
            cleared: The settings whose field was sent blank (`cleared_fields`)

        Returns:
            CheckUpdate schema ready for service layer
        """
        # Parse complex fields if provided
        tags_list = ChecksViewService.parse_tags(tags)
        agent_selector_dict = (
            ChecksViewService.parse_agent_selector(agent_selector)
            if agent_selector is not None
            else None
        )

        # Parse optional integers
        timeout_seconds_int = ChecksViewService.parse_optional_int(timeout_seconds)
        retry_attempts_int = ChecksViewService.parse_optional_int(retry_attempts)
        retry_interval_seconds_int = ChecksViewService.parse_optional_int(
            retry_interval_seconds
        )
        resend_notification_after_int = ChecksViewService.parse_optional_int(
            resend_notification_after
        )
        port_int = ChecksViewService.parse_optional_int(port)

        # Only the fields the form provided are set: CheckUpdate is a partial
        # update, and a field left unset keeps the check's current value.
        provided: dict[str, Any] = {
            "display_name": display_name,
            "check_type": check_type,
            "target": target,
            "enabled": enabled,
            "interval_seconds": interval,
            "http_method": http_method,
            "expected_status": expected_status,
            "accepted_statuses": accepted_statuses,
            "assertions": assertions,
            "keep_failed_answer": keep_failed_answer,
            "json_path": json_path,
            "expected_value": expected_value,
            "tags": tags_list,
            "assignment_mode": assignment_mode,
            "agent_selector": agent_selector_dict,
            "record_type": record_type,
            "nameserver": nameserver,
            "port": port_int,
            "expect_value": expect_value,
            "connection_string": connection_string,
            "query": query,
            "timeout_seconds": timeout_seconds_int,
            "verify_ssl": verify_ssl,
            "retry_attempts": retry_attempts_int,
            "retry_interval_seconds": retry_interval_seconds_int,
            "resend_notification_after": resend_notification_after_int,
            "depends_on_check_id": depends_on_check_id,
        }
        update_data = {k: v for k, v in provided.items() if v is not None}
        update_data.update(dict.fromkeys(cleared))
        if "retry_interval_seconds" in cleared:
            # Every check holds one: cleared, it is the default again.
            update_data["retry_interval_seconds"] = DEFAULT_RETRY_INTERVAL_SECONDS
        # A submitted-but-empty script or description clears the field.
        if script_code is not None:
            update_data["script_code"] = script_code or None
        if description is not None:
            update_data["description"] = description or None

        return CheckUpdate(**update_data)

    @staticmethod
    def build_bulk_requests(
        bulk_item_urls: list[str],
        bulk_item_names: list[str],
        interval: int,
        enabled: bool,
        tags: list[str] | None = None,
        expected_status: int | None = None,
        http_method: str | None = None,
        verify_ssl: bool = True,
        timeout_seconds: str | None = None,
        retry_attempts: str | None = None,
        retry_interval_seconds: str | None = None,
        resend_notification_after: str | None = None,
        accepted_statuses: list[str] | None = None,
        assertions: list[dict[str, Any]] | None = None,
        keep_failed_answer: bool | None = None,
    ) -> list[BulkCheckCreateRequest]:
        """
        Build bulk check create requests from form data.

        Args:
            bulk_item_urls: List of URLs from form
            bulk_item_names: List of display names from form
            interval: Check interval in seconds
            enabled: Whether checks are enabled
            tags: The tags, one an item
            ... (other form fields)

        Returns:
            List of BulkCheckCreateRequest objects
        """
        # Parse shared fields
        tags_list = ChecksViewService.parse_tags(tags)
        timeout_seconds_int = (
            ChecksViewService.parse_optional_int(timeout_seconds) or 10
        )
        retries = ChecksViewService.parse_optional_int(retry_attempts)
        retry_interval = ChecksViewService.parse_optional_int(retry_interval_seconds)
        resend_after = ChecksViewService.parse_optional_int(resend_notification_after)

        # The form posts the method as text; an unknown one is refused here (ValueError),
        # as the request schema would refuse it.
        method = http_method.strip().upper() if http_method else ""
        http_method_enum = HttpMethod(method) if method else None

        # Each check reads the assertions they share again.
        require_assertions_bounded([{"assertions": assertions}] * len(bulk_item_urls))

        # Build requests
        bulk_requests = []
        for url, display_name in zip(bulk_item_urls, bulk_item_names, strict=False):
            req = BulkCheckCreateRequest(
                url=url,
                display_name=display_name.strip() if display_name else None,
                interval_seconds=interval,
                timeout_seconds=timeout_seconds_int,
                enabled=enabled,
                tags=tags_list,
                expected_status=expected_status if expected_status else None,
                accepted_statuses=accepted_statuses,
                assertions=assertions,
                keep_failed_answer=keep_failed_answer,
                http_method=http_method_enum,
                verify_ssl=verify_ssl,
                resend_notification_after=resend_after,
                retry_attempts=retries,
                retry_interval_seconds=retry_interval,
            )
            bulk_requests.append(req)

        return bulk_requests
