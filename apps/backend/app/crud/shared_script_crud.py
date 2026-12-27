"""
Shared script CRUD - database queries for shared scripts and the checks that run them.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import Select, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.core.exceptions import CheckBusyException, DuplicateResourceException
from app.crud._request_wait import within_request_wait
from app.models.check_model import Check
from app.models.enum_model import CheckType
from app.models.shared_script_model import SharedScript


class SharedScriptCRUD:
    """Database queries for shared scripts."""

    @staticmethod
    async def add(db: AsyncSession, script: SharedScript) -> SharedScript:
        """Store a new script.

        Raises:
            DuplicateResourceException: One has its name.
        """
        name = script.name
        try:
            async with db.begin_nested():
                db.add(script)
                await db.flush()
        except IntegrityError:
            raise DuplicateResourceException(
                f"There is a shared script named {name} already"
            ) from None
        await db.refresh(script)
        return script

    @staticmethod
    async def save(db: AsyncSession, script: SharedScript) -> None:
        await db.flush()
        await db.refresh(script)

    @staticmethod
    async def delete(db: AsyncSession, script: SharedScript) -> None:
        await db.delete(script)
        await db.flush()

    @staticmethod
    async def get(db: AsyncSession, script_id: UUID) -> SharedScript | None:
        return await db.get(SharedScript, script_id)

    @staticmethod
    async def lock(db: AsyncSession, script_id: UUID) -> SharedScript | None:
        """The script as stored now, held until the transaction ends: no check starts to
        run it meanwhile (`hold_named`). A request waits a bounded time for a bulk change
        or an import that gives checks the script.

        Raises:
            CheckBusyException: The wait ran out; nothing was changed.
        """
        return await SharedScriptCRUD._held(
            db,
            select(SharedScript).where(SharedScript.id == script_id).with_for_update(),
        )

    @staticmethod
    async def _held(
        db: AsyncSession, query: Select[SharedScript]
    ) -> SharedScript | None:
        async def take() -> tuple[SharedScript | None]:
            return (await db.scalar(query.execution_options(populate_existing=True)),)

        taken = await within_request_wait(db, take)
        if taken is None:
            raise CheckBusyException()
        return taken[0]

    @staticmethod
    async def hold_named(db: AsyncSession, name: str) -> SharedScript | None:
        """The script of that name as stored now, kept from a change or a delete until
        the transaction ends. Raises CheckBusyException as `lock` does."""
        return await SharedScriptCRUD._held(
            db,
            select(SharedScript)
            .where(SharedScript.name == name)
            .with_for_update(read=True),
        )

    @staticmethod
    async def list_page(
        db: AsyncSession, *, skip: int, limit: int
    ) -> tuple[Sequence[SharedScript], int]:
        """A page of scripts by name, and how many there are."""
        total = await db.scalar(select(func.count()).select_from(SharedScript))
        rows = await db.scalars(
            select(SharedScript).order_by(SharedScript.name).offset(skip).limit(limit)
        )
        return rows.all(), total or 0

    @staticmethod
    async def names(db: AsyncSession) -> list[str]:
        # unbounded-reads: a picker offers every one
        return list(
            await db.scalars(select(SharedScript.name).order_by(SharedScript.name))
        )

    @staticmethod
    async def code_of(db: AsyncSession, name: str) -> str | None:
        """The code of the script of that name; None when there is none."""
        return await db.scalar(
            select(SharedScript.script_code).where(SharedScript.name == name)
        )

    @staticmethod
    async def codes(db: AsyncSession, script_ids: Collection[UUID]) -> dict[UUID, str]:
        """Each script's code, by id."""
        rows = await db.execute(
            select(SharedScript.id, SharedScript.script_code).where(
                SharedScript.id.in_(script_ids)
            )
        )
        return {row[0]: row[1] for row in rows}

    @staticmethod
    async def unlink_replaced(db: AsyncSession) -> None:
        """Unlink each check that has a script of its own, or runs none, from the shared
        one it is linked to."""
        await db.execute(
            update(Check)
            .where(
                Check.script_id.is_not(None),
                or_(
                    Check.script_code.is_not(None),
                    Check.check_type != CheckType.SYNTHETIC,
                ),
            )
            .values(script_id=None)
        )

    @staticmethod
    async def checks_unlinked(db: AsyncSession) -> list[Check]:
        """The synthetic checks that run no shared script, their own loaded."""
        # unbounded-reads: once, at a server's start
        rows = await db.scalars(
            select(Check)
            .where(Check.check_type == CheckType.SYNTHETIC, Check.script_id.is_(None))
            .options(undefer(Check.script_code))
            .order_by(Check.id)
        )
        return list(rows)

    @staticmethod
    async def save_settled(db: AsyncSession) -> None:
        """Write the checks `checks_unlinked` gave that were changed since."""
        await db.flush()

    @staticmethod
    async def checks_running(
        db: AsyncSession, script_ids: Collection[UUID]
    ) -> list[Check]:
        """The checks that run any of the scripts, enabled or not, as committed now."""
        # unbounded-reads: a change of a script reaches every one of them
        rows = await db.scalars(
            select(Check)
            .where(Check.script_id.in_(script_ids))
            .order_by(Check.id)
            .execution_options(populate_existing=True)
        )
        return list(rows)
