"""
Shared script core service - synthetic scripts that several checks run.

A shared script is code on every agent its checks run on, so making, changing and
deleting one is an admin's (`actor_is_admin`), as writing a check's own script is.

A change of its code is made under the locks every write of a synthetic check takes: the
placement lock, then the synthetic guard of each agent that owns a check running it, then
the script's row, which a check that starts to run it holds too. So no check is given it,
moved, or taken from it, and no agent comes to run one, between the count an admin is
answered and the change.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    ScriptInUseException,
    ScriptNotFoundException,
    StaleFormException,
    ValidationException,
)
from app.core.shown_digest import shown_digest
from app.core.synthetic_guard import require_admin_actor, validate_script
from app.core.telemetry import spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.shared_script_crud import SharedScriptCRUD
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode
from app.models.shared_script_model import SharedScript
from app.schemas.pagination_schema import build_pagination
from app.schemas.shared_script_schema import (
    SharedScriptCreate,
    SharedScriptPage,
    SharedScriptUpdate,
    SharedScriptView,
)
from app.services.core._check_script import settle_script
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.logger import get_logger
from app.shared.secret_reference import names_secret

logger = get_logger("luxswirl.services.shared_script")


def _require_no_reference(script_code: str) -> None:
    """Refuse code that holds a reference to a secret, which it would send as text.

    Raises:
        ValidationException: It does.
    """
    if names_secret(script_code):
        raise ValidationException(
            "A script holds no secret: name it in the check's script_secrets, and read "
            'it as params.secrets["name"]'
        )


class SharedScriptCoreService:
    """List, read, make, change and delete shared scripts."""

    @staticmethod
    @spanned()
    async def _agents_reached(
        db: AsyncSession, checks: Collection[Check]
    ) -> dict[UUID, set[UUID]]:
        """The agents each check may run on: its own, or every active one its selector
        matches (a distribute check's turn moves among them)."""
        placed = [c for c in checks if c.assignment_mode != AssignmentMode.MANUAL]
        active = await AgentCRUD.list_active_unloaded(db) if placed else []
        reached = {check.id: {check.agent_id} for check in checks}
        for check in placed:
            reached[check.id] = {
                agent.id
                for agent in AgentAssignmentCoreService.filter_agents_by_selector(
                    active, check.agent_selector
                )
            }
        return reached

    @staticmethod
    @spanned()
    async def _views(
        db: AsyncSession, scripts: Sequence[SharedScript]
    ) -> list[SharedScriptView]:
        checks = await SharedScriptCRUD.checks_running(db, [s.id for s in scripts])
        reached = await SharedScriptCoreService._agents_reached(db, checks)
        views = []
        for script in scripts:
            mine = [check.id for check in checks if check.script_id == script.id]
            views.append(
                SharedScriptView(
                    id=script.id,
                    name=script.name,
                    description=script.description,
                    script_code=script.script_code,
                    check_count=len(mine),
                    agent_count=len(set().union(*(reached[i] for i in mine))),
                    created_by=script.created_by,
                    updated_by=script.updated_by,
                    created_at=script.created_at,
                    updated_at=script.updated_at,
                )
            )
        return views

    @staticmethod
    @spanned()
    async def list_scripts(
        db: AsyncSession, *, page: int, per_page: int
    ) -> SharedScriptPage:
        """One page of shared scripts, by name."""
        page = max(1, page)
        scripts, total = await SharedScriptCRUD.list_page(
            db, skip=(page - 1) * per_page, limit=per_page
        )
        return SharedScriptPage.of(
            await SharedScriptCoreService._views(db, scripts),
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    @spanned()
    async def settle_links(db: AsyncSession) -> None:
        """At a start: a check changed on an earlier release, which knows no shared
        script and leaves the link, runs what it was given there; and one that a
        rollback gave a shared script's code names that script no more."""
        await SharedScriptCRUD.unlink_replaced(db)
        settled = [
            check.id
            for check in await SharedScriptCRUD.checks_unlinked(db)
            if await settle_script(db, check)
        ]
        if settled:
            await SharedScriptCRUD.save_settled(db)
            logger.warning(
                "Checks left on an earlier release with a script of their own run it, "
                "not the shared one they name",
                extra={"check_count": len(settled)},
            )

    @staticmethod
    @spanned()
    async def names(db: AsyncSession) -> list[str]:
        """Every shared script's name, for a check form."""
        return await SharedScriptCRUD.names(db)

    @staticmethod
    @spanned(ids=("script_id",))
    async def get_script(db: AsyncSession, script_id: UUID) -> SharedScriptView:
        """Raises ScriptNotFoundException."""
        script = await SharedScriptCRUD.get(db, script_id)
        if script is None:
            raise ScriptNotFoundException(script_id)
        (view,) = await SharedScriptCoreService._views(db, [script])
        return view

    @staticmethod
    def shown(script_code: str, description: str | None) -> str:
        """The digest of what a form of the script shows."""
        return shown_digest([f"code {script_code}", f"description {description!r}"])

    @staticmethod
    @spanned()
    async def create_script(
        db: AsyncSession,
        username: str,
        data: SharedScriptCreate,
        *,
        actor_is_admin: bool,
    ) -> SharedScriptView:
        """Keep a new shared script; no check runs it yet.

        Raises:
            AuthorizationException: The actor is no admin.
            SyntheticSecurityError: Its code is refused, as a check's own would be.
            DuplicateResourceException: One has its name.
        """
        require_admin_actor(actor_is_admin=actor_is_admin)
        validate_script(data.script_code, action="CREATE", check_name=data.name)
        _require_no_reference(data.script_code)
        script = await SharedScriptCRUD.add(
            db,
            SharedScript(
                name=data.name,
                description=data.description,
                script_code=data.script_code,
                created_by=username,
                updated_by=username,
            ),
        )
        return await SharedScriptCoreService.get_script(db, script.id)

    @staticmethod
    @spanned(ids=("script_id",))
    async def _held(
        db: AsyncSession, script_id: UUID
    ) -> tuple[SharedScript, set[UUID]]:
        """The script and the agents owning its checks, under the locks a change of it
        takes.

        Raises:
            ScriptNotFoundException: No such script.
            CheckBusyException: A lock was not free in time, or a check of another
                agent came to run it meanwhile; nothing was changed.
        """
        if not await CheckCRUD.hold_placement(db):
            raise CheckBusyException()
        owners = {
            check.agent_id
            for check in await SharedScriptCRUD.checks_running(db, [script_id])
        }
        if not await CheckCRUD.hold_synthetic_guard(db, owners):
            raise CheckBusyException()
        script = await SharedScriptCRUD.lock(db, script_id)
        if script is None:
            raise ScriptNotFoundException(script_id)
        checks = await SharedScriptCRUD.checks_running(db, [script_id])
        if not {check.agent_id for check in checks} <= owners:
            raise CheckBusyException()
        reached = await SharedScriptCoreService._agents_reached(db, checks)
        return script, owners.union(*reached.values())

    @staticmethod
    @spanned(ids=("script_id",))
    async def update_script(
        db: AsyncSession,
        username: str,
        script_id: UUID,
        data: SharedScriptUpdate,
        *,
        actor_is_admin: bool,
        drawn: str | None = None,
    ) -> SharedScriptView:
        """Change a shared script. New code runs in every check that names it, from each
        agent's next heartbeat; the answer says how many checks and agents that is.
        `drawn` is what a form of it showed as it was opened (`shown`): the form sends
        the code whole, so saved over a later change it would undo it.

        Raises:
            StaleFormException: The script changed since.
            AuthorizationException: The actor is no admin.
            SyntheticSecurityError: Its code is refused.
            ScriptNotFoundException, CheckBusyException: As `_held`.
        """
        require_admin_actor(actor_is_admin=actor_is_admin)
        if data.script_code is not None:
            validate_script(data.script_code, action="UPDATE")
            _require_no_reference(data.script_code)
        script, agent_ids = await SharedScriptCoreService._held(db, script_id)
        if drawn is not None and drawn != SharedScriptCoreService.shown(
            script.script_code, script.description
        ):
            raise StaleFormException(
                "This script changed since the form was opened, so nothing was saved: "
                "open it again"
            )
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(script, field, value)
        script.updated_by = username
        if data.script_code is not None:
            now = utc_now()
            for agent in await AgentCRUD.hold_many(db, agent_ids):
                agent.checks_updated_at = now
        # Written now, agents too: a later read of their rows would drop the change.
        await SharedScriptCRUD.save(db, script)
        logger.warning(
            "SECURITY AUDIT: Shared script changed",
            extra={
                "event": "shared_script_changed",
                "script_name": script.name,
                "new_code": data.script_code is not None,
                "agent_count": len(agent_ids),
                "username": username,
            },
        )
        return await SharedScriptCoreService.get_script(db, script_id)

    @staticmethod
    @spanned(ids=("script_id",))
    async def delete_script(
        db: AsyncSession, script_id: UUID, *, actor_is_admin: bool
    ) -> None:
        """Delete a shared script no check runs.

        Raises:
            AuthorizationException: The actor is no admin.
            ScriptNotFoundException: No such script.
            ScriptInUseException: A check runs it.
        """
        require_admin_actor(actor_is_admin=actor_is_admin)
        script = await SharedScriptCRUD.lock(db, script_id)
        if script is None:
            raise ScriptNotFoundException(script_id)
        running = await SharedScriptCRUD.checks_running(db, [script_id])
        if running:
            raise ScriptInUseException(script.name, len(running))
        await SharedScriptCRUD.delete(db, script)
