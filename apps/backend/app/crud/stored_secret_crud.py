"""
Stored secret CRUD - database queries for secrets, the agents they name and the checks
that refer to them.
"""

from collections.abc import Collection, Mapping, Sequence
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CheckBusyException, DuplicateResourceException
from app.crud._request_wait import within_request_wait
from app.models.stored_secret_model import CheckSecret, StoredSecret, StoredSecretAgent


class StoredSecretCRUD:
    """Database queries for stored secrets."""

    @staticmethod
    async def add(db: AsyncSession, secret: StoredSecret) -> StoredSecret:
        """Store a new secret.

        Raises:
            DuplicateResourceException: One has its name.
        """
        name = secret.name
        try:
            async with db.begin_nested():
                db.add(secret)
                await db.flush()
        except IntegrityError:
            raise DuplicateResourceException(
                f"There is a secret named {name} already"
            ) from None
        return secret

    @staticmethod
    async def save(db: AsyncSession, secret: StoredSecret) -> None:
        await db.flush()
        await db.refresh(secret)

    @staticmethod
    async def delete(db: AsyncSession, secret: StoredSecret) -> None:
        await db.delete(secret)
        await db.flush()

    @staticmethod
    async def get(db: AsyncSession, secret_id: UUID) -> StoredSecret | None:
        return await db.get(StoredSecret, secret_id)

    @staticmethod
    async def hold_to_change(db: AsyncSession, secret_id: UUID) -> StoredSecret | None:
        """The secret as stored now, held until the transaction ends: no check starts
        to refer to it meanwhile (`hold_named`). A request waits a bounded time for a
        write of checks that use it, an import among them.

        Raises:
            CheckBusyException: The wait ran out; nothing was changed.
        """

        async def take() -> tuple[StoredSecret | None]:
            found = await db.scalar(
                select(StoredSecret)
                .where(StoredSecret.id == secret_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            return (found,)

        taken = await within_request_wait(db, take)
        if taken is None:
            raise CheckBusyException()
        return taken[0]

    @staticmethod
    async def list_page(
        db: AsyncSession, *, skip: int, limit: int
    ) -> tuple[Sequence[StoredSecret], int]:
        """A page of secrets by name, and how many there are."""
        total = await db.scalar(select(func.count()).select_from(StoredSecret))
        rows = await db.scalars(
            select(StoredSecret).order_by(StoredSecret.name).offset(skip).limit(limit)
        )
        return rows.all(), total or 0

    @staticmethod
    async def names(
        db: AsyncSession, *, for_editors: bool, for_scripts: bool = False
    ) -> list[str]:
        """Every secret's name; `for_editors`, of those an editor may refer to;
        `for_scripts`, of those a script may be given."""
        query = select(StoredSecret.name).order_by(StoredSecret.name)
        if for_editors:
            query = query.where(StoredSecret.editors_may_use.is_(True))
        if for_scripts:
            query = query.where(StoredSecret.allow_scripts.is_(True))
        # unbounded-reads: a picker offers every one
        return list(await db.scalars(query))

    @staticmethod
    async def hold_named(
        db: AsyncSession, names: Collection[str]
    ) -> dict[str, StoredSecret]:
        """Those of `names` there are, as stored now, by name, kept from a change until
        the transaction ends."""
        rows = await db.scalars(
            select(StoredSecret)
            .where(StoredSecret.name.in_(names))
            .order_by(StoredSecret.name)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        return {secret.name: secret for secret in rows}

    @staticmethod
    async def named(
        db: AsyncSession, names: Collection[str]
    ) -> dict[str, StoredSecret]:
        """Those of `names` there are, as stored now, by name."""
        rows = await db.scalars(
            select(StoredSecret)
            .where(StoredSecret.name.in_(names))
            .execution_options(populate_existing=True)
        )
        return {secret.name: secret for secret in rows}

    # ── The agents a secret names ─────────────────────────────────────────────

    @staticmethod
    async def agent_ids(
        db: AsyncSession, secret_ids: Collection[UUID]
    ) -> dict[UUID, set[UUID]]:
        """The agents each secret may be given to, by secret."""
        found: dict[UUID, set[UUID]] = {secret_id: set() for secret_id in secret_ids}
        rows = await db.execute(
            select(StoredSecretAgent.secret_id, StoredSecretAgent.agent_id).where(
                StoredSecretAgent.secret_id.in_(secret_ids)
            )
        )
        for secret_id, agent_id in rows:
            found[secret_id].add(agent_id)
        return found

    @staticmethod
    async def any_kept_from_scripts(db: AsyncSession, agent_id: UUID) -> bool:
        """Whether a secret that scripts may not read may be given to the agent."""
        found = await db.scalar(
            select(StoredSecret.id)
            .join(StoredSecretAgent, StoredSecretAgent.secret_id == StoredSecret.id)
            .where(
                StoredSecretAgent.agent_id == agent_id,
                StoredSecret.allow_scripts.is_(False),
            )
            .limit(1)
        )
        return found is not None

    @staticmethod
    async def set_agents(
        db: AsyncSession, secret_id: UUID, agent_ids: Collection[UUID]
    ) -> None:
        """Make `agent_ids` the agents the secret may be given to."""
        had = (await StoredSecretCRUD.agent_ids(db, [secret_id]))[secret_id]
        wanted = set(agent_ids)
        if had - wanted:
            await db.execute(
                delete(StoredSecretAgent).where(
                    StoredSecretAgent.secret_id == secret_id,
                    StoredSecretAgent.agent_id.in_(had - wanted),
                )
            )
        db.add_all(
            StoredSecretAgent(secret_id=secret_id, agent_id=agent_id)
            for agent_id in wanted - had
        )
        await db.flush()

    # ── The checks that refer to a secret ─────────────────────────────────────

    @staticmethod
    async def check_counts(
        db: AsyncSession, secret_ids: Collection[UUID]
    ) -> dict[UUID, int]:
        """How many checks refer to each secret; one none does is left out."""
        rows = await db.execute(
            select(CheckSecret.secret_id, func.count())
            .where(CheckSecret.secret_id.in_(secret_ids))
            .group_by(CheckSecret.secret_id)
        )
        return {row[0]: row[1] for row in rows}

    @staticmethod
    async def judged(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> dict[UUID, dict[UUID, bool]]:
        """The references judged, by check: each secret, and whether an admin last set
        its use."""
        found: dict[UUID, dict[UUID, bool]] = {}
        rows = await db.execute(
            select(
                CheckSecret.check_id, CheckSecret.secret_id, CheckSecret.by_admin
            ).where(CheckSecret.check_id.in_(check_ids))
        )
        for check_id, secret_id, by_admin in rows:
            found.setdefault(check_id, {})[secret_id] = by_admin
        return found

    @staticmethod
    async def set_judged(
        db: AsyncSession, check_id: UUID, references: Mapping[UUID, bool]
    ) -> None:
        """Make `references` the check's judged ones."""
        await db.execute(delete(CheckSecret).where(CheckSecret.check_id == check_id))
        db.add_all(
            CheckSecret(check_id=check_id, secret_id=secret_id, by_admin=by_admin)
            for secret_id, by_admin in references.items()
        )
        await db.flush()
