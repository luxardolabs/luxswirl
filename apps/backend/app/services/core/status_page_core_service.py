"""
StatusPage service - business logic for status page operations.
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AgentNotFoundException,
    DuplicateResourceException,
    StalePageException,
    StatusPageNotFoundException,
    ValidationException,
)
from app.core.storable_text import storable_text
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.status_page_crud import StatusPageCRUD
from app.models.status_page_model import StatusPage
from app.schemas.admin_status_page_schema import (
    MAX_FILTER_GROUPS,
    MAX_GROUP_CHECKS,
    MAX_ITEMS,
    MAX_PAGE_CHECKS,
    EditorReorder,
    GroupFilter,
    GroupName,
    PageFilter,
    SortBy,
    SortDirection,
    page_filter,
)
from app.schemas.status_page_schema import (
    StatusPageCreate,
    StatusPageInDB,
    StatusPageUpdate,
)
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.shared.logger import get_logger

# PostgreSQL's lock_not_available: a NOWAIT lock another transaction holds.
_LOCK_NOT_AVAILABLE = "55P03"

_GROUP_NAME = TypeAdapter(GroupName)
_REORDER = TypeAdapter(EditorReorder)
_SORT_BY = TypeAdapter(SortBy)
_SORT_DIRECTION = TypeAdapter(SortDirection)


def _named_check_ids(items: list[dict[str, Any]]) -> set[str]:
    """The check ids a page's items name: its check items and its groups' lists."""
    named = {i["check_id"] for i in items if i.get("type") == "check"}
    for item in items:
        named.update(item.get("checks") or [])
    return named


def _item_cap(stored: list[dict[str, Any]]) -> int:
    """The most items a change may leave the page: the cap, or what it already
    holds past it."""
    return max(MAX_ITEMS, len(stored))


def _check_cap(stored: list[dict[str, Any]]) -> int:
    """The most checks a change may leave the page naming: the cap, or what it
    already names past it."""
    return max(MAX_PAGE_CHECKS, len(_named_check_ids(stored)))


def _filter_groups(items: list[dict[str, Any]]) -> int:
    """How many of a page's items are groups that pick their checks by a filter."""
    return sum(1 for i in items if i.get("type") == "group" and "filter" in i)


def _filter_group_cap(stored: list[dict[str, Any]]) -> int:
    """The most filter groups a change may leave the page: the cap, or what it
    already holds past it."""
    return max(MAX_FILTER_GROUPS, _filter_groups(stored))


def _oversized_groups(items: list[dict[str, Any]]) -> list[int]:
    """How many checks each group past MAX_GROUP_CHECKS lists, most first."""
    listed = (len(i.get("checks") or []) for i in items if i.get("type") == "group")
    return sorted((n for n in listed if n > MAX_GROUP_CHECKS), reverse=True)


def _room_for_one_more(items: list[dict[str, Any]], *, filter_group: bool) -> None:
    """Refuse an item past what one page holds (422)."""
    if len(items) >= MAX_ITEMS:
        raise ValidationException(f"A page holds at most {MAX_ITEMS} items")
    if filter_group and _filter_groups(items) >= MAX_FILTER_GROUPS:
        raise ValidationException(
            f"A page holds at most {MAX_FILTER_GROUPS} filter groups"
        )


def _repeated_checks(items: list[dict[str, Any]]) -> int:
    """How many of a page's check items show a check another one shows already."""
    shown = [i.get("check_id") for i in items if i.get("type") == "check"]
    return len(shown) - len(set(shown))


def _stored_filter(filter: dict[str, Any]) -> dict[str, Any]:
    """A group filter in the form the admin API stores it, or ValueError when it
    is not one."""
    return GroupFilter.model_validate(filter).stored()


def _filter_agents(filter: dict[str, Any]) -> list[UUID]:
    """The agent a stored filter names, if any."""
    return [UUID(filter["agent_id"])] if filter.get("agent_id") else []


logger = get_logger("luxswirl.services.status_page")


def _slug_taken(slug: str) -> DuplicateResourceException:
    return DuplicateResourceException(f"Status page with slug '{slug}' already exists")


class StatusPageCoreService:
    """Service for status page operations."""

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def get_status_page_by_id(
        db: AsyncSession, status_page_id: UUID
    ) -> StatusPage:
        """
        Get status page by UUID.

        Args:
            db: Database session
            status_page_id: Status page UUID

        Returns:
            StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
        """
        status_page = await StatusPageCRUD.get_by_id(db, status_page_id)
        if not status_page:
            raise StatusPageNotFoundException(str(status_page_id))
        return status_page

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def get_status_page_for_update(
        db: AsyncSession, status_page_id: UUID, *, wait: bool = False
    ) -> StatusPage:
        """The page to rewrite, row-locked until this transaction ends, so a
        concurrent write cannot change it between this read and the write.

        A request refuses a page another change holds (`wait=False`, the
        default); a background job with no statement timeout waits for it.

        Raises:
            StatusPageNotFoundException: If status page not found
            StalePageException: If another change of the page is in progress
                and `wait` is False
        """
        try:
            status_page = await StatusPageCRUD.get_by_id_for_update(
                db, status_page_id, nowait=not wait
            )
        except DBAPIError as exc:
            record_exception_in_span(exc)
            if _LOCK_NOT_AVAILABLE not in (
                getattr(exc.orig, "sqlstate", None),
                getattr(exc.orig, "pgcode", None),
            ):
                raise
            raise StalePageException(
                "Another change of this page is in progress, so nothing was "
                "changed. Try again."
            ) from exc
        if not status_page:
            raise StatusPageNotFoundException(str(status_page_id))
        return status_page

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def require_drawn_version(
        db: AsyncSession, status_page_id: UUID, drawn: datetime | None
    ) -> None:
        """Refuse an edit that names an item by its position unless it was made
        on the page as it is now.

        Every write to a page moves its updated_at, so an edit drawn from an
        older version may name another item at that position.

        Raises:
            StatusPageNotFoundException: If status page not found
            StalePageException: If the page changed since `drawn`, or no
                version was sent
        """
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        if drawn is None or status_page.updated_at != drawn:
            raise StalePageException(
                "The page changed since it was drawn, so nothing was changed. "
                "It has been redrawn; try again."
            )

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def get_status_page(db: AsyncSession, status_page_id: UUID) -> StatusPageInDB:
        """The status page as the web seam holds it — a DTO, not the ORM row.

        get_status_page_by_id stays ORM: eleven methods in this service read it
        and then mutate the row's items.
        """
        return StatusPageInDB.model_validate(
            await StatusPageCoreService.get_status_page_by_id(db, status_page_id)
        )

    @staticmethod
    @spanned()
    async def get_page_by_slug(db: AsyncSession, slug: str) -> StatusPageInDB | None:
        """The slug lookup, as a DTO for the seam."""
        page = await StatusPageCoreService.get_status_page_by_slug(db, slug)
        return StatusPageInDB.model_validate(page) if page else None

    @staticmethod
    @spanned()
    async def get_status_page_by_slug(db: AsyncSession, slug: str) -> StatusPage | None:
        """
        Get status page by slug.

        Args:
            db: Database session
            slug: URL-friendly slug

        Returns:
            StatusPage object or None if not found
        """
        # No page has a slug no column can hold (an address may name one, "%00").
        if not storable_text(slug):
            return None
        return await StatusPageCRUD.get_by_slug(db, slug)

    @staticmethod
    @spanned()
    async def create_status_page(
        db: AsyncSession, data: StatusPageCreate
    ) -> StatusPageInDB:
        """
        Create a new status page.

        Args:
            db: Database session
            data: StatusPage creation data

        Returns:
            Created StatusPage object

        Raises:
            DuplicateResourceException: If slug already exists
        """
        # Check if slug already exists
        existing = await StatusPageCoreService.get_status_page_by_slug(db, data.slug)
        if existing:
            raise _slug_taken(data.slug)

        # Create new status page
        status_page = StatusPage(
            name=data.name,
            slug=data.slug,
            description=data.description,
            is_public=data.is_public,
            config=data.config,
            items=data.items,
        )

        try:
            status_page = await StatusPageCRUD.add_page(db, status_page)
        except IntegrityError as e:
            record_exception_in_span(e)
            # Another request took the slug between the check and the insert.
            raise _slug_taken(data.slug) from e

        logger.info(
            "Created status page",
            extra={"slug": status_page.slug, "status_page_id": str(status_page.id)},
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def update_status_page(
        db: AsyncSession, status_page_id: UUID, data: StatusPageUpdate
    ) -> StatusPageInDB:
        """
        Update a status page.

        Args:
            db: Database session
            status_page_id: Status page UUID
            data: Update data

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            DuplicateResourceException: If new slug already exists
        """
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )

        # Check slug uniqueness if updating slug
        if data.slug and data.slug != status_page.slug:
            existing = await StatusPageCoreService.get_status_page_by_slug(
                db, data.slug
            )
            if existing:
                raise _slug_taken(data.slug)

        changes = {**data.model_dump(exclude_unset=True), "updated_at": utc_now()}
        try:
            status_page = await StatusPageCRUD.update_page(db, status_page, changes)
        except IntegrityError as e:
            record_exception_in_span(e)
            # Another request took the slug between the check and the write.
            raise _slug_taken(data.slug or "") from e

        logger.info(
            "Updated status page",
            extra={"slug": status_page.slug, "status_page_id": str(status_page.id)},
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def delete_status_page(
        db: AsyncSession, status_page_id: UUID, *, wait: bool = False
    ) -> None:
        """
        Delete a status page.

        Args:
            db: Database session
            status_page_id: Status page UUID
            wait: Wait for a change of the page in progress (the delete job,
                which runs with no statement timeout) rather than refuse

        Raises:
            StatusPageNotFoundException: If status page not found
            StalePageException: If another change of the page is in progress
                and `wait` is False
        """
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id, wait=wait
        )

        await StatusPageCRUD.delete_page(db, status_page)

        logger.info(
            "Deleted status page",
            extra={"slug": status_page.slug, "status_page_id": str(status_page.id)},
        )

    @staticmethod
    @spanned()
    async def list_status_pages(
        db: AsyncSession,
        is_public: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[StatusPageInDB], int]:
        """
        List status pages with pagination and filtering.

        Args:
            db: Database session
            is_public: Filter by public/private status (None = all)
            limit: Max results
            offset: Pagination offset

        Returns:
            Tuple of (status pages list, total count)
        """
        pages, total = await StatusPageCRUD.list_paginated(
            db, is_public=is_public, skip=offset, limit=limit
        )
        return [StatusPageInDB.model_validate(p) for p in pages], total

    @staticmethod
    @spanned(ids=("check_id", "status_page_id"))
    async def add_check_to_page(
        db: AsyncSession, status_page_id: UUID, check_id: UUID, order: int | None = None
    ) -> StatusPageInDB:
        """
        Add a check to a status page.

        Args:
            db: Database session
            status_page_id: Status page UUID
            check_id: Check UUID
            order: Display order (None = append to end)

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            ValueError: If the page already names the check, or no check has
                the id
            ValidationException: If the page holds no more items or checks
        """
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        named = _named_check_ids(status_page.items)
        if str(check_id) in named:
            raise ValueError("The check is already on the page")
        _room_for_one_more(status_page.items, filter_group=False)
        if len(named | {str(check_id)}) > MAX_PAGE_CHECKS:
            raise ValidationException(f"A page names at most {MAX_PAGE_CHECKS} checks")
        # The check must exist, as the admin API and the reorder require.
        if not await CheckCoreService.get_checks_by_ids(db, [check_id]):
            raise ValueError(f"No check has the id {check_id}")
        status_page.add_check(check_id, order)
        status_page.updated_at = utc_now()

        status_page = await StatusPageCRUD.save_page(db, status_page)

        logger.info(
            "Added check to status page",
            extra={
                "check_id": str(check_id),
                "slug": status_page.slug,
                "status_page_id": str(status_page.id),
            },
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def add_group_to_page(
        db: AsyncSession,
        status_page_id: UUID,
        name: str,
        filter: dict[str, Any] | None = None,
        order: int | None = None,
        collapsed: bool = False,
    ) -> StatusPageInDB:
        """
        Add a group to a status page.

        Args:
            db: Database session
            status_page_id: Status page UUID
            name: Group display name
            filter: Filter configuration for checks in group
            order: Display order (None = append to end)
            collapsed: Whether group is collapsed by default

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            ValueError: If the name or filter is not one a group takes
            ValidationException: If the page holds no more items, or no more
                filter groups for a filter group, or the filter's agent does
                not exist
        """
        name = _GROUP_NAME.validate_python(name)
        if filter is not None:
            filter = _stored_filter(filter)
            await StatusPageCoreService.require_agents(db, _filter_agents(filter))
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        _room_for_one_more(status_page.items, filter_group=filter is not None)
        status_page.add_group(name, filter, order, collapsed)
        status_page.updated_at = utc_now()

        status_page = await StatusPageCRUD.save_page(db, status_page)

        logger.info(
            "Added group to status page",
            extra={
                "group_name": name,
                "slug": status_page.slug,
                "status_page_id": str(status_page.id),
            },
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def remove_item_from_page(
        db: AsyncSession, status_page_id: UUID, index: int
    ) -> StatusPageInDB:
        """
        Remove an item from a status page by index.

        Args:
            db: Database session
            status_page_id: Status page UUID
            index: Item index to remove

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
        """
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        status_page.remove_item(index)
        status_page.updated_at = utc_now()

        status_page = await StatusPageCRUD.save_page(db, status_page)

        logger.info(
            "Removed item from status page",
            extra={
                "item_index": index,
                "slug": status_page.slug,
                "status_page_id": str(status_page.id),
            },
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def reorder_item(
        db: AsyncSession, status_page_id: UUID, from_index: int, to_index: int
    ) -> StatusPageInDB:
        """
        Reorder an item in a status page.

        Args:
            db: Database session
            status_page_id: Status page UUID
            from_index: Current position of item
            to_index: New position for item

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
        """
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        status_page.reorder_item(from_index, to_index)
        status_page.updated_at = utc_now()

        status_page = await StatusPageCRUD.save_page(db, status_page)

        logger.info(
            "Reordered item in status page",
            extra={
                "slug": status_page.slug,
                "status_page_id": str(status_page.id),
                "from_index": from_index,
                "to_index": to_index,
            },
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned()
    async def get_public_count(db: AsyncSession) -> int:
        """
        Get count of public status pages.

        Args:
            db: Database session

        Returns:
            Count of public status pages
        """
        return await StatusPageCRUD.count_public(db)

    @staticmethod
    @spanned()
    async def get_private_count(db: AsyncSession) -> int:
        """
        Get count of private status pages.

        Args:
            db: Database session

        Returns:
            Count of private status pages
        """
        return await StatusPageCRUD.count_private(db)

    @staticmethod
    def require_within_caps(
        items: list[dict[str, Any]], stored: list[dict[str, Any]]
    ) -> None:
        """Refuse items that grow a page past the caps; a page stored past
        them keeps what it holds, never more.

        Raises:
            ValidationException: If the items hold more than the page may
        """
        if len(items) > _item_cap(stored):
            raise ValidationException(f"A page holds at most {_item_cap(stored)} items")
        if len(_named_check_ids(items)) > _check_cap(stored):
            raise ValidationException(
                f"A page names at most {_check_cap(stored)} checks"
            )
        if _filter_groups(items) > _filter_group_cap(stored):
            raise ValidationException(
                f"A page holds at most {_filter_group_cap(stored)} filter groups"
            )
        StatusPageCoreService.require_groups_within_cap(items, stored)

    @staticmethod
    def require_groups_within_cap(
        items: list[dict[str, Any]], stored: list[dict[str, Any]]
    ) -> None:
        """Refuse a group that lists more checks than one may; a page stored
        with groups past the cap keeps as many, none longer.

        Raises:
            ValidationException: If more groups are past the cap than the page
                stores, or one is longer
        """
        over, held = _oversized_groups(items), _oversized_groups(stored)
        if len(over) > len(held) or any(
            new > old for new, old in zip(over, held, strict=False)
        ):
            raise ValidationException(
                f"A group lists at most {MAX_GROUP_CHECKS} checks"
            )

    @staticmethod
    def require_checks_once(
        items: list[dict[str, Any]], stored: list[dict[str, Any]]
    ) -> None:
        """Refuse items that show a check on its own more than once; a page
        stored with repeats keeps them, never more.

        Raises:
            ValidationException: If the items repeat more checks than the page does
        """
        if _repeated_checks(items) > _repeated_checks(stored):
            raise ValidationException("A check is on the page more than once")

    @staticmethod
    @spanned()
    async def require_agents(db: AsyncSession, agent_ids: Iterable[UUID]) -> None:
        """Refuse a filter whose agent does not exist.

        Raises:
            ValidationException: If no agent has one of the ids
        """
        for agent_id in dict.fromkeys(agent_ids):
            try:
                await AgentCoreService.get_agent_by_id(db, agent_id)
            except AgentNotFoundException as exc:
                record_exception_in_span(exc)
                raise ValidationException(f"No agent has the id {agent_id}") from None

    @staticmethod
    @spanned()
    async def config_with(
        db: AsyncSession,
        stored: dict[str, Any] | None,
        *,
        minutes: int | None,
        filter: PageFilter | None,
    ) -> dict[str, Any]:
        """A page's config with this window (as it is with None) and this filter (none
        with None), the rest of it kept.

        Raises:
            ValidationException: If the filter newly names an agent that does not
                exist: a page whose agent was deleted since still saves
        """
        config = dict(stored or {})
        if minutes is not None:
            config["status_bar_minutes"] = minutes
        held = page_filter(stored)
        if filter == held:
            return config
        if filter is None or filter.says_nothing:
            config.pop("filter", None)
            return config
        if filter.agent_id is not None and (
            held is None or filter.agent_id != held.agent_id
        ):
            await StatusPageCoreService.require_agents(db, [filter.agent_id])
        config["filter"] = filter.model_dump(mode="json")
        return config

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def reorder_all_items(
        db: AsyncSession, status_page_id: UUID, client_items: list[dict[str, Any]]
    ) -> StatusPageInDB:
        """
        Reorder all items in a status page based on client state.

        Processes client item data and rebuilds the items array maintaining
        original item data while applying new order and group membership.

        Args:
            db: Database session
            status_page_id: Status page UUID
            client_items: Items array from client (with oldIndex, type, checks)

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            ValueError: If an item is not one the editor sends
            ValidationException: If the items grow the page past a cap
        """
        reordered = _REORDER.validate_python(client_items)

        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )

        logger.info(
            "Reorder request",
            extra={
                "old_items": status_page.items,
                "client_items": client_items,
            },
        )

        # Each entry is at most one item: a page grows no further past the cap.
        if len(reordered) > _item_cap(status_page.items):
            raise ValidationException(
                f"A page holds at most {_item_cap(status_page.items)} items"
            )

        # Build new items array based on client state
        new_items = []
        placed_indexes = [
            item.old_index for item in reordered if item.old_index is not None
        ]
        placed = set(placed_indexes)
        if len(placed_indexes) != len(placed):
            raise ValueError("An item appears in the reorder more than once")
        for item in reordered:
            if item.old_index is None:
                # A check dragged out of a group: a check item of its own.
                new_items.append(
                    {"type": "check", "check_id": str(UUID(str(item.check_id)))}
                )
                continue
            if item.old_index >= len(status_page.items):
                continue
            if item.type == "group":
                group_item = status_page.items[item.old_index].copy()
                # A group that lists its checks takes the ones the editor sent.
                if "checks" in group_item:
                    group_item["checks"] = [
                        str(c) for c in dict.fromkeys(item.checks or [])
                    ]
                new_items.append(group_item)
            else:
                new_items.append(status_page.items[item.old_index])

        logger.info(
            "Reorder request - new items computed",
            extra={"new_items": new_items},
        )

        StatusPageCoreService.require_checks_once(new_items, status_page.items)
        StatusPageCoreService.require_groups_within_cap(new_items, status_page.items)
        named = _named_check_ids(new_items)
        if len(named) > _check_cap(status_page.items):
            raise ValidationException(
                f"A page names at most {_check_cap(status_page.items)} checks"
            )
        # Only a check dragged into a group leaves its own place; any other item
        # left out of the reorder would be deleted with it.
        grouped = {c for i in new_items for c in i.get("checks") or []}
        for index, stored in enumerate(status_page.items):
            if index not in placed and not (
                stored.get("type") == "check" and stored.get("check_id") in grouped
            ):
                raise ValueError("The reorder leaves out an item of the page")
        # A check new to the page must exist, as the admin API requires; a check
        # the page names may leave it only once it no longer exists, since a
        # reorder moves checks and removing one is the remove action's.
        stored_ids = _named_check_ids(status_page.items)
        new_ids = named - stored_ids
        lost_ids = stored_ids - named
        found = {
            str(c.id)
            for c in await CheckCoreService.get_checks_by_ids(
                db, [UUID(c) for c in new_ids | lost_ids]
            )
        }
        missing = sorted(new_ids - found)
        if missing:
            raise ValueError(f"No check has the id {missing[0]}")
        if lost_ids & found:
            raise ValueError("The reorder leaves out a check of the page")

        # Update the status page
        status_page.items = new_items
        status_page._reorder_items()
        status_page.updated_at = utc_now()
        attributes.flag_modified(status_page, "items")

        status_page = await StatusPageCRUD.save_page(db, status_page)

        logger.info(
            "Reordered all items in status page",
            extra={"slug": status_page.slug, "status_page_id": str(status_page.id)},
        )
        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def rename_group(
        db: AsyncSession, status_page_id: UUID, item_index: int, new_name: str
    ) -> StatusPageInDB:
        """
        Rename a group in a status page.

        Args:
            db: Database session
            status_page_id: Status page UUID
            item_index: Index of group item
            new_name: New group name

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            ValueError: If the name is not one a group takes
        """
        new_name = _GROUP_NAME.validate_python(new_name)
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )

        if 0 <= item_index < len(status_page.items):
            item = status_page.items[item_index]
            if item.get("type") == "group":
                item["name"] = new_name
                status_page.updated_at = utc_now()
                attributes.flag_modified(status_page, "items")

                status_page = await StatusPageCRUD.save_page(db, status_page)

                logger.info(
                    "Renamed group in status page",
                    extra={
                        "item_index": item_index,
                        "new_name": new_name,
                        "slug": status_page.slug,
                    },
                )

        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def update_group_filters(
        db: AsyncSession, status_page_id: UUID, item_index: int, filter: dict[str, Any]
    ) -> StatusPageInDB:
        """
        Update filters for a dynamic filter group.

        Args:
            db: Database session
            status_page_id: Status page UUID
            item_index: Index of group item
            filter: New filter configuration

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            ValueError: If the filter is not one a group takes
            ValidationException: If the filter newly names an agent that does
                not exist
        """
        filter = _stored_filter(filter)

        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )

        if 0 <= item_index < len(status_page.items):
            item = status_page.items[item_index]
            if item.get("type") == "group" and "filter" in item:
                # A filter stored naming an agent deleted since may keep it.
                if filter.get("agent_id") != (item["filter"] or {}).get("agent_id"):
                    await StatusPageCoreService.require_agents(
                        db, _filter_agents(filter)
                    )
                item["filter"] = filter
                status_page.updated_at = utc_now()
                attributes.flag_modified(status_page, "items")

                status_page = await StatusPageCRUD.save_page(db, status_page)

                logger.info(
                    "Updated filters for group in status page",
                    extra={
                        "item_index": item_index,
                        "slug": status_page.slug,
                    },
                )

        return StatusPageInDB.model_validate(status_page)

    @staticmethod
    @spanned(ids=("status_page_id",))
    async def update_group_sort(
        db: AsyncSession,
        status_page_id: UUID,
        item_index: int,
        sort_by: str,
        sort_direction: str,
    ) -> StatusPageInDB:
        """
        Update sort settings for a group.

        Args:
            db: Database session
            status_page_id: Status page UUID
            item_index: Index of group item
            sort_by: Sort field
            sort_direction: Sort direction (asc/desc)

        Returns:
            Updated StatusPage object

        Raises:
            StatusPageNotFoundException: If status page not found
            ValueError: If the sort is not one a group takes
        """
        sort_by = _SORT_BY.validate_python(sort_by)
        sort_direction = _SORT_DIRECTION.validate_python(sort_direction)
        status_page = await StatusPageCoreService.get_status_page_for_update(
            db, status_page_id
        )
        status_page.update_group_sort(item_index, sort_by, sort_direction)
        status_page.updated_at = utc_now()

        status_page = await StatusPageCRUD.save_page(db, status_page)

        logger.info(
            "Updated sort for group in status page",
            extra={
                "item_index": item_index,
                "slug": status_page.slug,
                "sort_by": sort_by,
                "sort_direction": sort_direction,
            },
        )

        return StatusPageInDB.model_validate(status_page)
