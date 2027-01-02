"""Check dependents service - the panel that says which checks depend on one."""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.target_origin import shown_target
from app.core.telemetry import spanned
from app.models.enum_model import CheckType, UserRole
from app.schemas.auth_schema import AuthedUser
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.views._check_form_urls import (
    build_alerts_page_url,
    build_check_form_urls,
)


class CheckDependentsViewService:
    """The dependents panel: what it shows, and what saving it changes."""

    @staticmethod
    @spanned()
    async def build_panel_context(
        db: AsyncSession,
        request: Request,
        current_user: AuthedUser,
        parent_check_id: UUID,
        check_type: CheckType | None = None,
        agent_name: str | None = None,
        tags: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        """The panel of `parent_check_id`: the checks that may depend on it, filtered,
        those that do ticked, and how many of these it does not list: the filters hide
        them, or they are synthetic and the user no admin."""
        parent = await CheckApiCoreService.get_check_view(db, parent_check_id)
        everything = await CheckApiCoreService.list_potential_dependent_views(
            db, parent_check_id
        )
        # A synthetic check's dependency is an admin's to change.
        candidates = [
            c
            for c in everything
            if current_user.role == UserRole.ADMIN
            or c.check_type != CheckType.SYNTHETIC
        ]

        needle = (search or "").strip().casefold()
        type_lc = check_type.lower().strip() if check_type else ""
        agent_lc = (agent_name or "").lower().strip()
        tag_lc = (tags or "").lower().strip()

        filtered = []
        for c in candidates:
            if type_lc and c.check_type.lower() != type_lc:
                continue
            if agent_lc:
                cand_agent = (c.agent.agent_name or "").lower() if c.agent else ""
                if agent_lc != cand_agent:
                    continue
            if tag_lc and (not c.tags or tag_lc not in [t.lower() for t in c.tags]):
                continue
            if needle:
                hay = f"{c.display_name} {shown_target(c.target, current_user.role)}".casefold()
                if needle not in hay:
                    continue
            filtered.append(c)

        filtered.sort(
            key=lambda c: (
                (c.agent.agent_name or "").lower() if c.agent else "",
                c.display_name.lower(),
            )
        )

        # post-db-filter: dependency eligibility needs the full candidate set; the tag list is aggregated across rows
        current_ids = {
            c.id for c in everything if c.depends_on_check_id == parent_check_id
        }
        # A candidate under another check moves here when it is ticked: say from where.
        elsewhere = {
            c.id: c.depends_on_check_id
            for c in filtered
            if c.depends_on_check_id not in (None, parent_check_id)
        }
        names = await CheckDependencyCoreService.names_of(db, elsewhere.values())
        now_under = {
            check_id: names.get(parent_id)
            for check_id, parent_id in elsewhere.items()
            if parent_id is not None
        }
        shown_ids = [c.id for c in filtered if c.id in current_ids]
        all_types = sorted({c.check_type for c in candidates})
        all_agents = sorted(
            # post-db-filter: dependency eligibility needs the full candidate set; the tag list is aggregated across rows
            {c.agent.agent_name for c in candidates if c.agent and c.agent.agent_name}
        )

        heartbeats = sorted(
            c.display_name
            for c in await CheckDependencyCoreService.list_dependents(
                db, parent_check_id
            )
            if c.check_type == CheckType.HEARTBEAT
        )

        return {
            # Each sets its parent in its own form.
            "heartbeats": heartbeats,
            "form_urls": build_check_form_urls(request, parent_check_id),
            "request": request,
            "alerts_page_url": build_alerts_page_url(request),
            "current_user": current_user,
            "parent": parent,
            # Each with the name of the other check it depends on now, if any.
            "candidates": [(c, now_under.get(c.id)) for c in filtered],
            "current_dependent_ids": current_ids,
            "shown_dependent_ids": shown_ids,
            "hidden_dependent_count": len(current_ids) - len(shown_ids),
            "check_type": check_type,
            "agent_name": agent_name or "",
            "tags": tags or "",
            "search": search or "",
            "all_types": all_types,
            "all_agents": all_agents,
        }

    @staticmethod
    @spanned()
    async def set_dependents(
        db: AsyncSession,
        parent_check_id: UUID,
        dependent_ids: list[str],
        shown_dependent_ids: list[UUID],
        current_user: AuthedUser,
    ) -> tuple[int, int]:
        """Attach the ticked checks, and detach those of `shown_dependent_ids` (the
        dependents the panel listed) that are not ticked."""
        ids = [UUID(i) for i in dependent_ids if i]
        return await CheckDependencyCoreService.set_dependents(
            db,
            parent_check_id,
            ids,
            actor_is_admin=current_user.role == UserRole.ADMIN,
            detachable=shown_dependent_ids,
        )
