"""A change to a user is judged on what is committed as it is made: the web's
acting admin is read again, and two changes to one user run one after the other.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest
from app.core.exceptions import AuthorizationException, LastActiveAdminException
from app.models.user_model import User
from app.schemas.user_schema import UserUpdate
from app.services.core.user_core_service import UserCoreService
from app.services.views.web_users_view_service import WebUsersViewService
from fixtures.factories import make_user
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PASSWORD = "Fresh-Harbor-Lantern-93!"
svc = UserCoreService()
web = WebUsersViewService()


async def _seed(maker, *users: User) -> None:
    async with maker() as s:
        s.add_all(users)
        await s.commit()


async def _stored(maker, user_id: UUID) -> User | None:
    async with maker() as s:
        return await s.get(User, user_id)


async def _create(s: AsyncSession, actor: UUID, _target: UUID) -> str | None:
    _, error = await web.create_user(
        s,
        username="made-late",
        password=PASSWORD,
        role="admin",
        full_name=None,
        is_active=True,
        must_change_password=False,
        actor_id=actor,
        created_by="admin",
    )
    return error


async def _update(s: AsyncSession, actor: UUID, target: UUID) -> str | None:
    _, error = await web.update_user(
        s,
        target,
        role="admin",
        full_name=None,
        is_active=True,
        must_change_password=None,
        actor_id=actor,
    )
    return error


async def _delete(s: AsyncSession, actor: UUID, target: UUID) -> str | None:
    return (await web.delete_user(s, target, actor_id=actor))[1]


async def _reset(s: AsyncSession, actor: UUID, target: UUID) -> str | None:
    return (await web.reset_password(s, target, PASSWORD, actor_id=actor))[1]


async def _unlock(s: AsyncSession, actor: UUID, target: UUID) -> str | None:
    return (await web.unlock_user(s, target, actor_id=actor))[1]


@pytest.mark.parametrize("change", [_create, _update, _delete, _reset, _unlock])
@pytest.mark.parametrize("lost", [{"role": "viewer"}, {"is_active": False}, None])
async def test_a_web_change_is_refused_once_the_actor_is_no_admin(
    worker_db,
    change: Callable[[AsyncSession, UUID, UUID], Awaitable[str | None]],
    lost: dict[str, object] | None,
) -> None:
    """The request's session has already read the actor, as the sign-in check does."""
    actor, other = make_user(role="admin"), make_user(role="admin")
    target = make_user(role="viewer")
    await _seed(worker_db, actor, other, target)
    async with worker_db() as request:
        seen = await request.get(User, actor.id)
        assert seen is not None and seen.role == "admin"
        if lost is not None:
            async with worker_db() as s:
                await svc.update_user(
                    s, actor.id, UserUpdate.model_validate(lost), actor_id=actor.id
                )
                await s.commit()

        error = await change(request, actor.id, target.id)

    assert error == (None if lost is None else "Admin access required")


async def test_the_actor_check_reads_past_a_user_the_session_holds(worker_db) -> None:
    actor, other = make_user(role="admin"), make_user(role="admin")
    await _seed(worker_db, actor, other)
    async with worker_db() as request:
        held = await request.get(User, actor.id)
        async with worker_db() as s:
            await svc.update_user(
                s, actor.id, UserUpdate(role="viewer"), actor_id=actor.id
            )
            await s.commit()
        with pytest.raises(AuthorizationException):
            await svc.require_active_admin(request, actor.id)
        assert held is not None


async def test_a_disable_that_meets_an_enable_is_not_lost(worker_db) -> None:
    user, admin = make_user(role="editor", is_active=False), make_user(role="admin")
    await _seed(worker_db, user, admin)
    async with worker_db() as enabling, worker_db() as disabling:
        await svc.update_user(
            enabling, user.id, UserUpdate(is_active=True), actor_id=admin.id
        )
        disable = asyncio.create_task(
            svc.update_user(
                disabling, user.id, UserUpdate(is_active=False), actor_id=admin.id
            )
        )
        await asyncio.sleep(0.3)
        assert not disable.done(), "the disable did not wait for the enable"
        await enabling.commit()
        answered = await disable
        await disabling.commit()

    stored = await _stored(worker_db, user.id)
    assert answered.is_active is False
    assert stored is not None and stored.is_active is False


@pytest.mark.parametrize("removal", ["demote", "delete"])
async def test_admins_removed_at_the_same_moment_never_deadlock(
    worker_db, removal: str
) -> None:
    """Each removal takes its own admin first and then weighs the others. Of two who
    delete each other, the later is refused as no admin once the first is through."""
    for _ in range(5):
        a, b = make_user(role="admin"), make_user(role="admin")
        await _seed(worker_db, a, b)

        async def remove(user_id: UUID, by: UUID) -> bool:
            async with worker_db() as s:
                try:
                    if removal == "delete":
                        await svc.delete_user(s, user_id, actor_id=by)
                    else:
                        await svc.update_user(
                            s, user_id, UserUpdate(role="viewer"), actor_id=by
                        )
                except LastActiveAdminException, AuthorizationException:
                    return False
                await s.commit()
                return True

        removed = await asyncio.gather(remove(a.id, b.id), remove(b.id, a.id))

        assert sorted(removed) == [False, True]
        async with worker_db() as s:
            left = await s.get(User, b.id if removed[0] else a.id)
            assert left is not None and left.role == "admin"
            # The next round starts with no admin.
            left.role = "viewer"
            await s.commit()


async def test_a_user_made_admin_as_they_are_deleted_still_counts(worker_db) -> None:
    """The delete judges the row as the promotion left it: the last active admin,
    since the admin who made them one stepped down with it."""
    user, admin = make_user(role="viewer"), make_user(role="admin")
    await _seed(worker_db, user, admin)
    async with worker_db() as promoting, worker_db() as deleting:
        for one, role in ((user, "admin"), (admin, "viewer")):
            await svc.update_user(
                promoting, one.id, UserUpdate(role=role), actor_id=admin.id
            )
        delete = asyncio.create_task(
            svc.delete_user(deleting, user.id, actor_id=admin.id)
        )
        await asyncio.sleep(0.3)
        await promoting.commit()
        with pytest.raises(LastActiveAdminException):
            await delete
        await deleting.rollback()
