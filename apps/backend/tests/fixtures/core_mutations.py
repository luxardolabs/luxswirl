"""The cases of `auth/test_core_mutations.py`: for each core method that writes for a
user, users who may not have it act, one who may, and the rows it would change.

Every user is a real row, and each case has rows of its own.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import UUID

from app.core.datetime_utils import utc_now
from app.models.enum_model import HttpMethod, MaintenanceJobKind
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.admin_user_schema import (
    AdminPasswordReset,
    AdminUserCreate,
    AdminUserUpdate,
)
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.user_schema import UserUpdate
from app.services.core.admin_user_core_service import AdminUserCoreService
from app.services.core.api_audit_core_service import ApiAuditCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.user_core_service import UserCoreService
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.factories import make_user

type Case = Callable[[], Awaitable[dict[str, Any]]]

PASSWORD = "Fresh-Harbor-Lantern-93!"
CORE = "app.services.core"


class _Seed:
    """The rows the cases are made of, stored in one session."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def user(self, role: str, **fields: Any) -> UUID:
        user = make_user(role=role, **fields)
        self.db.add(user)
        await self.db.flush()
        return user.id

    async def no_admins(self) -> list[UUID]:
        """An editor, a viewer, and an admin whose account is disabled."""
        return [
            await self.user("editor"),
            await self.user("viewer"),
            await self.user("admin", is_active=False),
        ]

    async def session(self, user_id: UUID) -> str:
        return (await AuthCoreService().create_session(self.db, user_id))[1]

    async def token(self, user_id: UUID) -> UUID:
        data = ApiTokenCreate(name="case", scopes=["*:read"])
        return (await ApiTokenCoreService.create_token(self.db, user_id, data))[0].id

    async def job(self, owner_id: UUID) -> UUID:
        job = MaintenanceJob(
            kind=MaintenanceJobKind.BULK_CHECK_DELETE, params={}, owner_id=owner_id
        )
        self.db.add(job)
        await self.db.flush()
        return job.id

    async def by_an_admin(self, service: object, **arguments: Any) -> dict[str, Any]:
        """A case of what only an active admin may do."""
        return {
            "session": self.db,
            "service": service,
            "actor": "actor_id",
            "denied": await self.no_admins(),
            "allowed": await self.user("admin"),
            "arguments": {"db": self.db, **arguments},
        }


def _admin_user_cases(seed: _Seed) -> dict[str, list[Case]]:
    admin = AdminUserCoreService()

    async def create() -> dict[str, Any]:
        data = AdminUserCreate(username="made-by-an-admin", password=PASSWORD)
        return await seed.by_an_admin(admin, actor_name="admin", data=data)

    async def update() -> dict[str, Any]:
        viewer = await seed.user("viewer")
        data = AdminUserUpdate(role="admin")
        return await seed.by_an_admin(admin, user_id=viewer, data=data)

    async def update_of_their_own_name() -> dict[str, Any]:
        """What a user may change by their own form, they may not by the admin's way."""
        data = AdminUserUpdate(full_name="Another Name")
        made = await seed.by_an_admin(admin, data=data)
        made["denied"] = made["denied"][:1]
        made["arguments"]["user_id"] = made["denied"][0]
        return made

    async def delete() -> dict[str, Any]:
        return await seed.by_an_admin(admin, user_id=await seed.user("viewer"))

    async def reset() -> dict[str, Any]:
        viewer = await seed.user("viewer")
        data = AdminPasswordReset(new_password=PASSWORD)
        return await seed.by_an_admin(admin, user_id=viewer, data=data)

    async def unlock() -> dict[str, Any]:
        locked = await seed.user("viewer", failed_login_attempts=4)
        return await seed.by_an_admin(admin, user_id=locked)

    service = f"{CORE}.admin_user_core_service:AdminUserCoreService"
    return {
        f"{service}.create_user": [create],
        f"{service}.update_user": [update, update_of_their_own_name],
        f"{service}.delete_user": [delete],
        f"{service}.reset_password": [reset],
        f"{service}.unlock_user": [unlock],
    }


def _user_cases(seed: _Seed) -> dict[str, list[Case]]:
    async def update(change: UserUpdate) -> dict[str, Any]:
        """The first denied user may change their own name, and nothing else."""
        target = await seed.user("viewer")
        await seed.session(target)
        await seed.token(target)
        made = await seed.by_an_admin(
            UserCoreService(), user_id=target, user_data=change
        )
        made["own"] = {
            "user_id": made["denied"][0],
            "user_data": UserUpdate(full_name="Their Own Name"),
        }
        return made

    async def rename() -> dict[str, Any]:
        return await update(UserUpdate(full_name="Another Name"))

    async def change_role() -> dict[str, Any]:
        return await update(UserUpdate(role="editor"))

    async def disable() -> dict[str, Any]:
        return await update(UserUpdate(is_active=False))

    async def raise_own_role() -> dict[str, Any]:
        """Nobody but an admin changes a role, their own included."""
        made = await update(UserUpdate(full_name="Me", role="admin"))
        made["arguments"]["user_id"] = made["denied"][1]
        return made

    async def disabled_account() -> dict[str, Any]:
        """A disabled account changes nothing of its own either."""
        made = await update(UserUpdate(full_name="Me"))
        made["arguments"]["user_id"] = made["denied"][2]
        return made

    async def delete() -> dict[str, Any]:
        viewer = await seed.user("viewer")
        return await seed.by_an_admin(UserCoreService(), user_id=viewer)

    async def unlock() -> dict[str, Any]:
        until = utc_now() + timedelta(hours=1)
        locked = await seed.user("viewer", failed_login_attempts=5, locked_until=until)
        return await seed.by_an_admin(UserCoreService(), user_id=locked)

    service = f"{CORE}.user_core_service:UserCoreService"
    return {
        f"{service}.update_user": [
            rename,
            change_role,
            disable,
            raise_own_role,
            disabled_account,
        ],
        f"{service}.delete_user": [delete],
        f"{service}.unlock_user": [unlock],
    }


def _token_cases(seed: _Seed) -> dict[str, list[Case]]:
    async def create() -> dict[str, Any]:
        return {
            "session": seed.db,
            "service": ApiTokenCoreService(),
            "actor": "user_id",
            "denied": [await seed.user("admin", is_active=False)],
            "allowed": await seed.user("viewer"),
            "arguments": {
                "db": seed.db,
                "data": ApiTokenCreate(name="mine", scopes=["*"]),
            },
        }

    async def revoke(owner: UUID) -> dict[str, Any]:
        token = await seed.token(owner)
        made = await seed.by_an_admin(ApiTokenCoreService(), token_id=token)
        made["own"] = {"token_id": await seed.token(made["denied"][0])}
        return made

    async def revoke_own() -> dict[str, Any]:
        owner = await seed.user("editor")
        return {**await revoke(owner), "allowed": owner}

    async def revoke_as_admin() -> dict[str, Any]:
        return await revoke(await seed.user("editor"))

    async def revoke_all(owner: UUID) -> dict[str, Any]:
        await seed.token(owner)
        made = await seed.by_an_admin(
            ApiTokenCoreService(), user_id=owner, reason="case"
        )
        await seed.token(made["denied"][0])
        made["own"] = {"user_id": made["denied"][0]}
        return made

    async def revoke_all_own() -> dict[str, Any]:
        owner = await seed.user("editor")
        return {**await revoke_all(owner), "allowed": owner}

    async def revoke_all_as_admin() -> dict[str, Any]:
        return await revoke_all(await seed.user("editor"))

    service = f"{CORE}.api_token_core_service:ApiTokenCoreService"
    return {
        f"{service}.create_token": [create],
        f"{service}.revoke_token": [revoke_own, revoke_as_admin],
        f"{service}.revoke_all_for_user": [revoke_all_own, revoke_all_as_admin],
    }


def _auth_cases(seed: _Seed) -> dict[str, list[Case]]:
    async def create_session() -> dict[str, Any]:
        return {
            "session": seed.db,
            "service": AuthCoreService(),
            "actor": "user_id",
            "denied": [await seed.user("admin", is_active=False)],
            "allowed": await seed.user("viewer"),
            "arguments": {"db": seed.db},
        }

    async def end_held_session() -> dict[str, Any]:
        """The browser's last session was another user's."""
        held = await seed.session(await seed.user("editor"))
        return {
            "session": seed.db,
            "service": AuthCoreService(),
            "actor": "user_id",
            "allowed": await seed.user("viewer"),
            "arguments": {"db": seed.db, "token": held},
        }

    async def logout_all(owner: UUID) -> dict[str, Any]:
        await seed.session(owner)
        made = await seed.by_an_admin(AuthCoreService(), user_id=owner)
        await seed.session(made["denied"][0])
        made["own"] = {"user_id": made["denied"][0]}
        return made

    async def logout_own() -> dict[str, Any]:
        owner = await seed.user("editor")
        return {**await logout_all(owner), "allowed": owner}

    async def logout_as_admin() -> dict[str, Any]:
        return await logout_all(await seed.user("editor"))

    async def reset() -> dict[str, Any]:
        viewer = await seed.user("viewer")
        return await seed.by_an_admin(
            AuthCoreService(), user_id=viewer, new_password=PASSWORD
        )

    service = f"{CORE}.auth_core_service:AuthCoreService"
    return {
        f"{service}.create_session": [create_session],
        f"{service}.end_held_session": [end_held_session],
        f"{service}.logout_all_sessions": [logout_own, logout_as_admin],
        f"{service}.reset_password": [reset],
    }


def _maintenance_job_cases(seed: _Seed) -> dict[str, list[Case]]:
    async def cancel(owner: UUID, *, as_admin: bool) -> dict[str, Any]:
        job = await seed.job(owner)
        made = await seed.by_an_admin(
            MaintenanceJobCoreService(), job_id=job, actor_is_admin=as_admin
        )
        made["own"] = {"job_id": await seed.job(made["denied"][0])}
        return made

    async def by_its_owner() -> dict[str, Any]:
        """An admin whose request may not act as one is refused another's job too."""
        owner = await seed.user("editor")
        made = await cancel(owner, as_admin=False)
        made["denied"].append(made["allowed"])
        made["allowed"] = owner
        return made

    async def by_an_admin() -> dict[str, Any]:
        """An owner who is no longer an editor is refused their own job."""
        owner = await seed.user("viewer")
        made = await cancel(owner, as_admin=True)
        made["denied"].append(owner)
        return made

    service = f"{CORE}.maintenance_job_core_service:MaintenanceJobCoreService"
    return {f"{service}.cancel": [by_its_owner, by_an_admin]}


def _audit_cases(seed: _Seed) -> dict[str, list[Case]]:
    async def log_call() -> dict[str, Any]:
        caller = await seed.user("viewer")
        return {
            "session": seed.db,
            "service": ApiAuditCoreService(),
            "actor": "user_id",
            "allowed": caller,
            "arguments": {
                "db": seed.db,
                "api_token_id": await seed.token(caller),
                "method": HttpMethod.GET,
                "route": "/api/v1/admin/me",
                "status_code": 200,
                "duration_ms": 1,
                "ip_address": None,
                "user_agent": None,
            },
        }

    service = f"{CORE}.api_audit_core_service:ApiAuditCoreService"
    return {f"{service}.log_call": [log_call]}


def cases_of(db: AsyncSession) -> dict[str, list[Case]]:
    """Each method, as the asserter's MUTATIONS names it, and its cases on `db`."""
    seed = _Seed(db)
    return {
        **_admin_user_cases(seed),
        **_user_cases(seed),
        **_token_cases(seed),
        **_auth_cases(seed),
        **_maintenance_job_cases(seed),
        **_audit_cases(seed),
    }
