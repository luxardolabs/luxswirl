"""
Status pages view service — context building for the
status-page admin and public-view endpoints.

Wraps StatusPageCoreService (core) for status-page CRUD and orchestrates
the dashboard rendering view-model assembly via DashboardRender.
"""

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.query_params import split_csv
from app.core.render_cache import RenderCache
from app.core.target_origin import reads_full_target
from app.core.telemetry import spanned
from app.models.enum_model import CheckHealthStatus, CheckType, MaintenanceJobKind
from app.schemas.admin_status_page_schema import (
    NO_AGENT,
    PageFilter,
    page_filter,
)
from app.schemas.agent_schema import AgentOption
from app.schemas.auth_schema import AuthedUser
from app.schemas.maintenance_job_schema import MaintenanceJobResponse
from app.schemas.pagination_schema import build_pagination
from app.schemas.status_page_schema import (
    ALLOWED_TIME_RANGES,
    DashboardItemShown,
    DashboardItemUrls,
    FilterGroupMatch,
    StatusPageCreate,
    StatusPageInDB,
    StatusPageRow,
    StatusPageUpdate,
    StatusPageUrls,
)
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.maintenance_window_core_service import (
    MaintenanceWindowCoreService,
)
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.status_page_core_service import StatusPageCoreService
from app.services.views._dashboard_render import DashboardRender
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.status_pages")


# How long an anonymous render is kept: an open page asks every 20 s, so it is at
# most this much older than what a render would say.
PUBLIC_RENDER_SECONDS = 15
public_renders = RenderCache(
    ttl=PUBLIC_RENDER_SECONDS, max_entries=64, max_bytes=64 * 1024 * 1024
)

type DrawContent = Callable[[dict[str, Any]], str]
"""Draws a status page's refreshed part from its context (the web layer's)."""


@contextmanager
def _refusing_deep_json() -> Iterator[None]:
    """A form field's JSON nested past what the parser follows is a ValueError (a
    400), as text that is no JSON is."""
    try:
        yield
    except RecursionError:
        raise ValueError("The JSON nests too deeply") from None


def _changed(sent: str | None, stored: str | None) -> bool:
    """Whether a form field was edited: a browser sends each line break as CRLF."""
    return (sent or "").replace("\r\n", "\n") != (stored or "").replace("\r\n", "\n")


def _filter_text(stored: PageFilter | None) -> tuple[str, str]:
    """A page's filter as its form's two fields hold it: the agent, and the tags."""
    if stored is None:
        return "", ""
    return str(stored.agent_id or ""), ", ".join(stored.tags)


def _posted_filter(agent_id: UUID | None, tags: Sequence[str]) -> PageFilter | None:
    posted = PageFilter(agent_id=agent_id, tags=list(tags))
    return None if posted.says_nothing else posted


def _filter_choices(
    agents: Sequence[AgentOption], stored: PageFilter | None
) -> dict[str, Any]:
    """What the form needs of the page's filter. An agent that is not offered (one
    deleted since) is offered as it is stored: a save that does not touch it keeps
    it, and the page does not come to show every agent's checks."""
    agent_id, tags = _filter_text(stored)
    offered = [(str(agent.id), agent.agent_name or str(agent.id)) for agent in agents]
    if agent_id and agent_id not in {value for value, _ in offered}:
        gone = (
            "A filter that cannot be read: no check matches"
            if stored is not None and stored.agent_id == NO_AGENT
            else "An agent that is not in use"
        )
        offered.insert(0, (agent_id, gone))
    return {
        "filter_agents": offered,
        "filter_agent_id": agent_id,
        "filter_tags": tags,
        "filter_drawn": f"{agent_id}|{tags}",
    }


def _filter_says(choices: dict[str, Any]) -> str | None:
    """A page's filter in words, for the editor."""
    said = []
    if choices["filter_agent_id"]:
        name = dict(choices["filter_agents"])[choices["filter_agent_id"]]
        said.append(f"of the agent {name}")
    if choices["filter_tags"]:
        said.append(f"tagged any of {choices['filter_tags']}")
    return " and ".join(said) or None


def _normalize_status_bar_minutes(minutes: int | None) -> int:
    """Coerce status_bar_minutes to one of the allowed windows; default 30."""
    if minutes in ALLOWED_TIME_RANGES:
        return minutes
    return 30


# The label each allowed range is shown as in the selector.
TIME_RANGE_LABELS: dict[int, str] = {
    30: "30m",
    60: "1h",
    120: "2h",
    240: "4h",
    480: "8h",
    1440: "24h",
}


def _time_range_choices(base_url: str, *, selected: int) -> list[dict[str, object]]:
    """The public page's time-range selector, ready to render.

    Args:
        base_url: The public status page path the options link to.
        selected: The range currently in effect.

    Returns:
        One entry per allowed range with its label, href and current flag.
    """
    return [
        {
            "minutes": minutes,
            "label": TIME_RANGE_LABELS[minutes],
            "url": f"{base_url}?time_range={minutes}",
            "is_current": minutes == selected,
        }
        for minutes in ALLOWED_TIME_RANGES
    ]


def _resolve_time_range(
    query_value: int | None, page_config: dict[str, Any] | None
) -> int:
    """Pick time-range minutes: query > page config > default 30."""
    if query_value is not None and query_value in ALLOWED_TIME_RANGES:
        return query_value
    config = page_config or {}
    cfg_minutes = config.get("status_bar_minutes", 30)
    return cfg_minutes if cfg_minutes in ALLOWED_TIME_RANGES else 30


def build_status_page_urls(
    request: Request, page_id: UUID, slug: str
) -> StatusPageUrls:
    # .path, not str(): url_for returns an absolute url built from the request's
    # scheme/host, which behind TLS-terminating nginx can emit http:// into https://.
    def u(name: str, **kw: object) -> str:
        return request.url_for(name, **kw).path

    return StatusPageUrls(
        edit_form=u("status_pages.edit", status_page_id=page_id),
        manage=u("status_pages.manage", status_page_id=page_id),
        delete=u("status_pages.delete", status_page_id=page_id),
        update=u("status_pages.update", status_page_id=page_id),
        available_checks=u(
            "status_page_items.available_checks", status_page_id=page_id
        ),
        public=u("public_status_pages.show", slug=slug),
        reorder=u("status_page_items.reorder", status_page_id=page_id),
        add_check=u("status_page_items.add_check", status_page_id=page_id),
        add_group=u("status_page_items.add_group", status_page_id=page_id),
        items=u("status_page_items.index", status_page_id=page_id),
    )


def _dashboard_item_urls(
    request: Request, status_page_id: UUID, index: int
) -> DashboardItemUrls:
    """The item routes for the item at `index`, resolved by route name."""

    def u(name: str, **kw: object) -> str:
        return str(request.app.url_path_for(name, status_page_id=status_page_id, **kw))

    return DashboardItemUrls(
        remove=u("status_page_items.delete", item_index=index),
        rename_group=u("status_page_groups.rename", item_index=index),
        update_group_filters=u("status_page_groups.update_filters", item_index=index),
        sort=u("status_page_groups.sort", item_index=index),
    )


def _item_shown(
    item: dict[str, Any], index: int, context: dict[str, Any]
) -> DashboardItemShown:
    """What the item at `index` shows, resolved from the dashboard context's
    maps (keyed by group index and by check id)."""
    details: dict[Any, Any] = context.get("check_details_map", {})
    if "filter" in item:
        matches = context.get("filter_group_matches", {})
        match = matches.get(index, FilterGroupMatch())
        return DashboardItemShown(matching_checks=list(match.checks), match=match)
    if item.get("checks"):
        ordered = context.get("container_group_sorted_checks", {})
        ids = ordered.get(index, item["checks"])
        return DashboardItemShown(
            group_checks=[(check_id, details.get(check_id)) for check_id in ids]
        )
    if item.get("type") == "check":
        return DashboardItemShown(check=details.get(item.get("check_id")))
    return DashboardItemShown()


def _dashboard_items(
    request: Request, status_page: StatusPageInDB, context: dict[str, Any]
) -> list[tuple[dict[str, Any], DashboardItemUrls, DashboardItemShown]]:
    """Each dashboard item with its finished hrefs and what it shows.

    The item routes address an item by its position, so the pairing is built
    here, in `status_page.items` order, rather than looked up by loop index in
    the template (or spelled into the manage page's script).
    """
    return [
        (
            item,
            _dashboard_item_urls(request, status_page.id, index),
            _item_shown(item, index, context),
        )
        for index, item in enumerate(status_page.items or [])
    ]


def _signed_in(current_user: AuthedUser | None) -> AuthedUser | None:
    """The user a public status page treats as signed in.

    A user who must still change their password is anonymous here: the forced
    change comes before any other page (FLEET-ADMIN-BOOTSTRAP-STANDARD §5),
    and these routes read the optional user, which skips that gate.
    """
    if current_user is None or current_user.must_change_password:
        return None
    return current_user


class StatusPagesViewService:
    """View-layer wrapper for /status-pages and /status/{slug} endpoints."""

    # ---- list / forms / manage page contexts -------------------------------

    @staticmethod
    @spanned()
    async def build_list_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        is_public: str,
        page: int,
        per_page: int | None,
    ) -> dict[str, Any]:
        """Status-pages index (paginated)."""
        if per_page is None:
            per_page = await SettingsCoreService.get_setting(
                db, "general.default_page_size", 50
            )
        offset = (page - 1) * per_page

        is_public_filter: bool | None = None
        if is_public == "true":
            is_public_filter = True
        elif is_public == "false":
            is_public_filter = False

        status_pages, total = await StatusPageCoreService.list_status_pages(
            db=db, is_public=is_public_filter, limit=per_page, offset=offset
        )
        public_count = await StatusPageCoreService.get_public_count(db)
        private_count = await StatusPageCoreService.get_private_count(db)

        filters = {"is_public": is_public}
        pagination = build_pagination(
            page=page, per_page=per_page, total=total, filters=filters
        )
        return {
            "request": request,
            "current_user": current_user,
            "status_pages": [
                StatusPageRow(
                    **dict(sp), urls=build_status_page_urls(request, sp.id, sp.slug)
                )
                for sp in status_pages
            ],
            "public_count": public_count,
            "private_count": private_count,
            "filters": filters,
            "pagination": pagination,
            "page_title": "Status Pages",
            # The page's own path: filters and pagination re-request it.
            "list_url": str(request.app.url_path_for("status_pages.index")),
            "create_form_url": str(request.app.url_path_for("status_pages.new")),
        }

    @staticmethod
    @spanned()
    async def build_create_form_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """Empty status-page form."""
        return {
            **_filter_choices(await AgentCoreService.get_admitted_agents(db), None),
            "request": request,
            "current_user": current_user,
            "status_page": None,
            "status_bar_minutes": _normalize_status_bar_minutes(None),
            "create_url": str(request.app.url_path_for("status_pages.create")),
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def build_edit_form_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
    ) -> dict[str, Any]:
        """Populated status-page form (raises StatusPageNotFoundException if missing)."""
        status_page = await StatusPageCoreService.get_status_page(db, status_page_id)
        return {
            **_filter_choices(
                await AgentCoreService.get_admitted_agents(db),
                page_filter(status_page.config),
            ),
            "status_bar_minutes": _resolve_time_range(None, status_page.config),
            "sp_urls": build_status_page_urls(
                request, status_page.id, status_page.slug
            ),
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def build_manage_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
    ) -> dict[str, Any]:
        """Full manage page — items, filters, available checks."""
        status_page = await StatusPageCoreService.get_status_page(db, status_page_id)
        context = await DashboardRender.build_dashboard_context(db, status_page)
        all_tags = await CheckCoreService.get_all_tags_combined(db)
        filtered_checks = await DashboardRender.get_filtered_checks_with_status(
            db=db, limit=1000
        )
        dashboard_check_ids = DashboardRender.extract_check_ids_from_items(
            status_page.items
        )

        return {
            "sp_urls": build_status_page_urls(
                request, status_page.id, status_page.slug
            ),
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            "filtered_checks": filtered_checks,
            "dashboard_check_ids": set(dashboard_check_ids),
            **context,
            "all_tags": all_tags,
            "filter_says": _filter_says(
                _filter_choices(context["all_agents"], page_filter(status_page.config))
            ),
            "page_title": f"Manage: {status_page.name}",
        }

    @staticmethod
    @spanned(ids=("agent_id", "status_page_id"))
    async def build_available_checks_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        agent_id: UUID | None,
        check_type: CheckType | None,
        status: CheckHealthStatus | None,
        tags: str | None,
        search: str | None,
    ) -> dict[str, Any]:
        """Available-checks filter partial."""
        filtered_checks = await DashboardRender.get_filtered_checks_with_status(
            db=db,
            agent_id=agent_id or None,
            check_type=check_type or None,
            status=status or None,
            tags=split_csv(tags),
            search=search or None,
            search_full_target=reads_full_target(current_user.role),
            limit=1000,
        )
        status_page = await StatusPageCoreService.get_status_page(db, status_page_id)
        # UUIDs, as each check's id is: the page's top-level and grouped checks.
        dashboard_check_ids = set(
            DashboardRender.extract_check_ids_from_items(status_page.items)
        )
        return {
            "request": request,
            "current_user": current_user,
            "filtered_checks": filtered_checks,
            "dashboard_check_ids": dashboard_check_ids,
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def require_drawn_version(
        db: AsyncSession, status_page_id: UUID, drawn: datetime | None
    ) -> None:
        """An edit naming an item by position applies only to the page it was
        drawn from (StatusPageCoreService.require_drawn_version)."""
        await StatusPageCoreService.require_drawn_version(db, status_page_id, drawn)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def build_dashboard_items_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
    ) -> dict[str, Any]:
        """Dashboard items partial (used after filter changes)."""
        status_page = await StatusPageCoreService.get_status_page(db, status_page_id)
        context = await DashboardRender.build_dashboard_context(db, status_page)
        all_tags = await CheckCoreService.get_all_tags_combined(db)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
            "all_tags": all_tags,
        }

    # ---- mutations: create / update / delete -------------------------------

    @staticmethod
    @spanned()
    async def create_status_page(
        db: AsyncSession,
        name: str,
        slug: str,
        description: str,
        is_public: bool,
        status_bar_minutes: int,
        filter_agent_id: UUID | None,
        filter_tags: str,
    ) -> StatusPageInDB:
        """Create a status page (validates status_bar_minutes)."""
        config = await StatusPageCoreService.config_with(
            db,
            None,
            minutes=_normalize_status_bar_minutes(status_bar_minutes),
            filter=_posted_filter(filter_agent_id, split_csv(filter_tags) or ()),
        )
        data = StatusPageCreate(
            name=name,
            slug=slug,
            description=description if description else None,
            is_public=is_public,
            config=config,
            items=[],
        )
        status_page = await StatusPageCoreService.create_status_page(db, data)
        logger.info(
            "Created status page",
            extra={"slug": status_page.slug, "status_page_id": str(status_page.id)},
        )
        return status_page

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def update_status_page(
        db: AsyncSession,
        status_page_id: UUID,
        name: str,
        slug: str,
        description: str,
        is_public: bool,
        status_bar_minutes: int,
        filter_agent_id: UUID | None,
        filter_tags: str,
        filter_drawn: str | None,
    ) -> StatusPageInDB:
        """Update a status page (merges existing config with new status_bar_minutes).

        The form sends every field back, so only those edited are written: text
        stored before a rule existed stays, and the page still saves. The page's
        filter is written when it is not what the form was drawn with
        (`filter_drawn`), so a form older than the filter never clears it.
        """
        # Held until the write: another change of the config is not undone.
        existing_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        stored = page_filter(existing_page.config)
        if filter_drawn is None:
            wanted = stored
        else:
            # Each half as it is stored, unless this form changed it.
            drawn_agent, _, drawn_tags = filter_drawn.partition("|")
            half = stored or PageFilter()
            wanted = _posted_filter(
                half.agent_id
                if str(filter_agent_id or "") == drawn_agent
                else filter_agent_id,
                half.tags
                if filter_tags == drawn_tags
                else split_csv(filter_tags) or (),
            )
        config = await StatusPageCoreService.config_with(
            db,
            existing_page.config,
            minutes=_normalize_status_bar_minutes(status_bar_minutes),
            filter=wanted,
        )

        edited: dict[str, str | None] = {}
        if _changed(name, existing_page.name):
            edited["name"] = name
        if _changed(slug, existing_page.slug):
            edited["slug"] = slug
        if _changed(description, existing_page.description):
            edited["description"] = description or None
        data = StatusPageUpdate.model_validate(
            {**edited, "is_public": is_public, "config": config}
        )
        updated_page = await StatusPageCoreService.update_status_page(
            db, status_page_id, data
        )
        logger.info(
            "Updated status page",
            extra={"slug": updated_page.slug, "status_page_id": str(updated_page.id)},
        )
        return updated_page

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def enqueue_delete(
        db: AsyncSession, status_page_id: UUID, owner_id: UUID | None = None
    ) -> MaintenanceJobResponse:
        """Enqueue a status_page_delete maintenance job (the cascade runs in the worker)."""
        await StatusPageCoreService.get_status_page(db, status_page_id)  # 404 cleanly
        return await MaintenanceJobCoreService.enqueue(
            db,
            kind=MaintenanceJobKind.STATUS_PAGE_DELETE,
            target_id=status_page_id,
            owner_id=owner_id,
        )

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def delete_status_page(db: AsyncSession, status_page_id: UUID) -> None:
        """Delete a status page."""
        await StatusPageCoreService.delete_status_page(db, status_page_id)
        logger.info(
            "Deleted status page",
            extra={"status_page_id": str(status_page_id)},
        )

    # ---- mutations: dashboard items ----------------------------------------

    @staticmethod
    @spanned(ids=("check_id", "status_page_id"))
    async def add_check_to_dashboard(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        check_id: UUID,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """
        Add a check to the dashboard.

        Returns (context, error). Error string: "no_items" (server-side issue
        after add). check_id is UUID-validated at the router boundary.
        On success returns a context dict for the dashboard_item_single partial.
        """
        status_page = await StatusPageCoreService.add_check_to_page(
            db, status_page_id, check_id
        )
        logger.info(
            "Added check to status page",
            extra={
                "check_id": str(check_id),
                "status_page_id": str(status_page_id),
            },
        )

        if not status_page.items:
            logger.error("No items in status page after adding check")
            return None, "no_items"

        context = await DashboardRender.build_dashboard_context(db, status_page)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
        }, None

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def remove_item_from_dashboard(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        item_index: int,
    ) -> dict[str, Any]:
        """Remove an item, return context for dashboard_items partial refresh."""
        status_page = await StatusPageCoreService.remove_item_from_page(
            db, status_page_id, item_index
        )
        logger.info(
            "Removed item from status page",
            extra={"item_index": item_index, "status_page_id": str(status_page_id)},
        )
        context = await DashboardRender.build_dashboard_context(db, status_page)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def reorder_dashboard_items(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        items_json: str,
    ) -> dict[str, Any]:
        """Reorder dashboard items, return refreshed dashboard_items context."""
        with _refusing_deep_json():
            items = json.loads(items_json)
        await StatusPageCoreService.reorder_all_items(db, status_page_id, items)
        logger.info(
            "Reordered items in status page",
            extra={"status_page_id": str(status_page_id)},
        )
        status_page = await StatusPageCoreService.get_status_page(db, status_page_id)
        context = await DashboardRender.build_dashboard_context(db, status_page)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def add_group_to_dashboard(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        name: str,
        filter_json: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Add a group; returns (context, error)."""
        name = name or "New Group"
        with _refusing_deep_json():
            filter = json.loads(filter_json) if filter_json is not None else None

        status_page = await StatusPageCoreService.add_group_to_page(
            db, status_page_id, name, filter
        )
        logger.info(
            "Added container group to status page",
            extra={
                "group_name": name,
                "status_page_id": str(status_page_id),
            },
        )

        if not status_page.items:
            logger.error("No items in status page after adding group")
            return None, "no_items"

        context = await DashboardRender.build_dashboard_context(db, status_page)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
        }, None

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def rename_group(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        item_index: int,
        new_name: str,
    ) -> dict[str, Any]:
        """Rename a group, return refreshed dashboard_items context."""
        status_page = await StatusPageCoreService.rename_group(
            db, status_page_id, item_index, new_name
        )
        logger.info(
            "Renamed group in status page",
            extra={
                "item_index": item_index,
                "new_name": new_name,
                "status_page_id": str(status_page_id),
            },
        )
        context = await DashboardRender.build_dashboard_context(db, status_page)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def update_group_filters(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        item_index: int,
        filter_json: str,
    ) -> dict[str, Any]:
        """Update filters for a dynamic filter group, return dashboard_items context."""
        with _refusing_deep_json():
            filter = json.loads(filter_json) if filter_json else {}
        await StatusPageCoreService.update_group_filters(
            db, status_page_id, item_index, filter
        )
        logger.info(
            "Updated filters for group in status page",
            extra={
                "item_index": item_index,
                "status_page_id": str(status_page_id),
            },
        )
        status_page = await StatusPageCoreService.get_status_page(db, status_page_id)
        context = await DashboardRender.build_dashboard_context(db, status_page)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
        }

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def update_group_sort(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        status_page_id: UUID,
        item_index: int,
        sort_by: str,
        sort_direction: str,
    ) -> dict[str, Any]:
        """Update group sort settings, return refreshed dashboard_items context."""
        status_page = await StatusPageCoreService.update_group_sort(
            db, status_page_id, item_index, sort_by, sort_direction
        )
        logger.info(
            "Updated sort for group in status page",
            extra={
                "item_index": item_index,
                "status_page_id": str(status_page_id),
                "sort_by": sort_by,
                "sort_direction": sort_direction,
            },
        )
        context = await DashboardRender.build_dashboard_context(db, status_page)
        all_tags = await CheckCoreService.get_all_tags_combined(db)
        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "dashboard_items": _dashboard_items(request, status_page, context),
            **context,
            "all_tags": all_tags,
        }

    # ---- public view (GET /status/{slug} and partial) ----------------------

    @staticmethod
    def public_login_redirect_url(request: Request, slug: str) -> str:
        """Sign-in href for a private status page, returning to that page after.

        Both paths come from the route table by name, so neither the login page
        nor the public page's path has a second home here.
        """
        login = request.app.url_path_for("auth.login_page")
        page = request.app.url_path_for("public_status_pages.show", slug=slug)
        return f"{login}?{urlencode({'redirect': page})}"

    @staticmethod
    @spanned()
    async def _public_content(
        db: AsyncSession,
        request: Request,
        status_page: StatusPageInDB,
        time_range: int | None,
        draw: DrawContent,
    ) -> str:
        """The page's refreshed part (overall status and cards), drawn by `draw`.

        A public page's is kept for PUBLIC_RENDER_SECONDS per page, version and
        range, since anyone may ask for it: the page itself is read on every
        request, so one edited is drawn anew at once and one made private is
        never answered from here; so are the maintenance windows marked for the
        status pages, so one unmarked is gone at once. It holds nothing about who
        asks.
        """
        minutes = _resolve_time_range(time_range, status_page.config)

        async def render() -> str:
            return draw(
                {
                    **await DashboardRender.render_public_dashboard(
                        db, status_page, time_range_minutes=minutes
                    ),
                    # One finished choice per time-range option, label, href and
                    # whether it is the current one, so the selector only renders.
                    "time_range_choices": _time_range_choices(
                        request.url_for(
                            "public_status_pages.show", slug=status_page.slug
                        ).path,
                        selected=minutes,
                    ),
                }
            )

        if not status_page.is_public:
            return await render()
        windows = await MaintenanceWindowCoreService.shown_version(db)
        return await public_renders.get(
            (status_page.id, status_page.updated_at, minutes, windows), render
        )

    @staticmethod
    @spanned()
    async def build_public_view(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser | None,
        slug: str,
        time_range: int | None,
        draw: DrawContent,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """
        Resolve a public status page by slug, its content drawn by `draw`.

        Returns (context, signal). signal ∈ {None, "not_found", "redirect_login", error_str}.
          - context populated, signal None → render full page
          - context None, signal "not_found" → 404
          - context None, signal "redirect_login" → 307 to login
        """
        current_user = _signed_in(current_user)
        status_page = await StatusPageCoreService.get_page_by_slug(db, slug)
        if not status_page:
            return None, "not_found"
        if not status_page.is_public and not current_user:
            return None, "redirect_login"

        return {
            "request": request,
            "current_user": current_user,
            "status_page": status_page,
            "page_title": status_page.name,
            "content_html": await StatusPagesViewService._public_content(
                db, request, status_page, time_range, draw
            ),
            "time_range_minutes": _resolve_time_range(time_range, status_page.config),
            "partial_url_base": request.url_for(
                "public_status_pages.partial", slug=status_page.slug
            ).path,
        }, None

    @staticmethod
    @spanned()
    async def build_public_view_partial(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser | None,
        slug: str,
        time_range: int | None,
        draw: DrawContent,
    ) -> tuple[str, int]:
        """
        Same as build_public_view but for HTMX polling partial.

        Returns (html, http_status): the content with 200, nothing with 404 or 401.
        """
        current_user = _signed_in(current_user)
        status_page = await StatusPageCoreService.get_page_by_slug(db, slug)
        if not status_page:
            return "", 404
        if not status_page.is_public and not current_user:
            return "", 401
        return await StatusPagesViewService._public_content(
            db, request, status_page, time_range, draw
        ), 200

    # ---- helpers -----------------------------------------------------------

    @staticmethod
    def build_error_partial_context(
        request: Request, current_user: AuthedUser | None, error: str
    ) -> dict[str, Any]:
        """Common error-partial context."""
        return {
            "request": request,
            "current_user": current_user,
            "error": error,
        }
