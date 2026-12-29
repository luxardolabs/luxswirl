"""Which checks of a bulk action its actor may change."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.synthetic_guard import SYNTHETIC
from app.crud.check_crud import CheckCRUD
from app.services.core.check_dependency_core_service import CheckDependencyCoreService


async def bulk_permitted(
    db: AsyncSession,
    check_ids: list[UUID],
    *,
    actor_is_admin: bool,
    for_delete: bool = False,
) -> tuple[list[UUID], list[str]]:
    """The ids an actor may change in bulk, and one error per id refused.

    A synthetic check is an admin's to change in any way (`update_check`),
    so a non-admin's bulk action leaves each one alone and reports it. A
    bulk job runs long, so it holds no synthetic guard: the checks it may
    change are held in id order (FOR UPDATE for a delete, else FOR NO KEY
    UPDATE) and judged again as stored, so one made synthetic in flight is
    refused too, and a check refused at first is never held. A bulk delete
    holds the dependency lock on them already; any other takes it here.
    """
    if actor_is_admin or not check_ids:
        if not for_delete:
            await CheckDependencyCoreService.hold_chained(db, check_ids)
        return check_ids, []
    synthetic = {
        check.id
        for check in await CheckCRUD.get_with_agent_by_ids(db, check_ids)
        if check.check_type == SYNTHETIC
    }
    changing = [check_id for check_id in check_ids if check_id not in synthetic]
    held = (
        await CheckCRUD.get_locked_by_ids(db, changing, for_delete=True)
        if for_delete
        else await CheckDependencyCoreService.hold_for_change(db, changing)
    )
    synthetic |= {check.id for check in held if check.check_type == SYNTHETIC}
    return (
        [check_id for check_id in check_ids if check_id not in synthetic],
        [
            f"Check {check_id}: synthetic checks require admin privileges"
            for check_id in check_ids
            if check_id in synthetic
        ],
    )
