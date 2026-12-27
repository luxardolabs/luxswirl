"""
Stored secret core service - secrets made, changed and deleted by admins.

A secret is answered without its value (`StoredSecretView`). The value is read in one
place, where an agent is served the checks that use it (`_secret_use.given_secrets`).

A change of a secret holds its row, then the agents it names and named: the order a
save of a check takes (its row, the secrets, its agent), so the two never cross.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    SecretInUseException,
    SecretNotFoundException,
    StaleFormException,
    ValidationException,
)
from app.core.shown_digest import shown_digest
from app.crud.agent_crud import AgentCRUD
from app.crud.stored_secret_crud import StoredSecretCRUD
from app.models.enum_model import UNADMITTED_AGENT_STATUSES
from app.models.stored_secret_model import StoredSecret
from app.schemas.agent_schema import AgentOption
from app.schemas.pagination_schema import build_pagination
from app.schemas.stored_secret_schema import (
    StoredSecretCreate,
    StoredSecretPage,
    StoredSecretUpdate,
    StoredSecretView,
)
from app.services.core._secret_use import AUTH_OFF, agent_refusal, scripts_refusal
from app.services.core.agent_core_service import AgentCoreService
from app.shared.logger import get_logger
from app.shared.secret_reference import Origin

logger = get_logger("luxswirl.services.stored_secret")


def _origins(sent: Sequence[str]) -> list[str]:
    """The addresses, each as it is compared, once.

    Raises:
        ValidationException: One is no address a secret can go to. It is not quoted: it
            may be a URL with a credential in it.
    """
    try:
        return list(dict.fromkeys(str(Origin.parse(text.strip())) for text in sent))
    except ValueError as e:
        raise ValidationException(str(e)) from None


def _require_a_place(origins: Collection[str], *, allow_scripts: bool) -> None:
    if not origins and not allow_scripts:
        raise ValidationException(
            "Name at least one address the secret may be sent to, or allow scripts"
        )


class StoredSecretCoreService:
    """List, read, make, change and delete stored secrets."""

    @staticmethod
    async def _views(
        db: AsyncSession, secrets: Sequence[StoredSecret]
    ) -> list[StoredSecretView]:
        ids = [secret.id for secret in secrets]
        agents = await StoredSecretCRUD.agent_ids(db, ids)
        counts = await StoredSecretCRUD.check_counts(db, ids)
        return [
            StoredSecretView(
                id=secret.id,
                name=secret.name,
                description=secret.description,
                origins=secret.origins,
                agent_ids=sorted(agents[secret.id]),
                allow_unverified_tls=secret.allow_unverified_tls,
                allow_scripts=secret.allow_scripts,
                editors_may_use=secret.editors_may_use,
                check_count=counts.get(secret.id, 0),
                value_set_at=secret.value_set_at,
                created_by=secret.created_by,
                updated_by=secret.updated_by,
                created_at=secret.created_at,
                updated_at=secret.updated_at,
            )
            for secret in secrets
        ]

    @staticmethod
    async def list_secrets(
        db: AsyncSession, *, page: int, per_page: int
    ) -> StoredSecretPage:
        """One page of secrets, by name."""
        page = max(1, page)
        secrets, total = await StoredSecretCRUD.list_page(
            db, skip=(page - 1) * per_page, limit=per_page
        )
        return StoredSecretPage.of(
            await StoredSecretCoreService._views(db, secrets),
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    async def agents_to_choose(
        db: AsyncSession, named: Collection[UUID] = ()
    ) -> list[AgentOption]:
        """The agents a form offers: each that takes checks, and each of `named` that
        does not now, so that saving the form never takes one away unseen."""
        offered = await AgentCoreService.list_agent_options(db)
        missing = set(named) - {agent.id for agent in offered}
        kept = await AgentCRUD.list_by_ids(db, missing) if missing else []
        return [*offered, *(AgentOption.model_validate(agent) for agent in kept)]

    @staticmethod
    async def names_for(db: AsyncSession, *, actor_is_admin: bool) -> list[str]:
        """The names a check form offers: the secrets the person may refer to."""
        return await StoredSecretCRUD.names(db, for_editors=not actor_is_admin)

    @staticmethod
    def shown(secret: StoredSecretView) -> str:
        """The digest of what a form of the secret shows, and of its value's age."""
        return shown_digest(
            [
                f"value {secret.value_set_at.isoformat()}",
                f"description {secret.description}",
                f"tls {secret.allow_unverified_tls}",
                f"scripts {secret.allow_scripts}",
                f"editors {secret.editors_may_use}",
                *(f"origin {origin}" for origin in secret.origins),
                *(f"agent {agent_id}" for agent_id in secret.agent_ids),
            ]
        )

    @staticmethod
    async def names_for_scripts(db: AsyncSession) -> list[str]:
        """The secrets a script may be given."""
        return await StoredSecretCRUD.names(db, for_editors=False, for_scripts=True)

    @staticmethod
    async def get_secret(db: AsyncSession, secret_id: UUID) -> StoredSecretView:
        """Raises SecretNotFoundException."""
        secret = await StoredSecretCRUD.get(db, secret_id)
        if secret is None:
            raise SecretNotFoundException(secret_id)
        (view,) = await StoredSecretCoreService._views(db, [secret])
        return view

    @staticmethod
    async def _hold_agents(
        db: AsyncSession,
        named: Collection[UUID],
        others: Collection[UUID] = (),
        *,
        allow_scripts: bool,
    ) -> None:
        """Hold the agents a secret names, and `others` it named, and have each load
        its checks again.

        Raises:
            ValidationException: One of `named` is no agent, takes no checks, or cannot
                be given a secret, or this one, which is kept from scripts.
        """
        agents = {
            agent.id: agent
            for agent in await AgentCRUD.hold_many(db, {*named, *others})
        }
        for agent_id in named:
            agent = agents.get(agent_id)
            if agent is None or agent.is_server:
                raise ValidationException(f"No agent has the id {agent_id}")
            if agent_id in others:
                continue
            refused = agent_refusal(agent)
            if agent.approval_status in UNADMITTED_AGENT_STATUSES:
                refused = f"It is {agent.approval_status}: it takes no checks"
            if refused:
                raise ValidationException(
                    f"The agent {agent.agent_name or agent_id} cannot be given a "
                    f"secret. {refused}"
                )
            if not allow_scripts and (runs := await scripts_refusal(db, agent)):
                raise ValidationException(
                    f"{runs}. Turn on allow_scripts (on the form, Allow on agents that "
                    "run synthetic checks), or name an agent that runs none"
                )
        now = utc_now()
        for agent in agents.values():
            agent.checks_updated_at = now

    @staticmethod
    async def create_secret(
        db: AsyncSession, username: str, data: StoredSecretCreate
    ) -> StoredSecretView:
        """Keep a new secret.

        Raises:
            DuplicateResourceException: One has its name.
            ValidationException: An address or an agent it cannot go to, or the server
                runs with authentication off.
        """
        if not settings.security.auth_enabled:
            raise ValidationException(AUTH_OFF)
        origins = _origins(data.origins)
        _require_a_place(origins, allow_scripts=data.allow_scripts)
        secret = await StoredSecretCRUD.add(
            db,
            StoredSecret(
                name=data.name,
                value=data.secret_value.get_secret_value(),
                value_set_at=utc_now(),
                description=data.description,
                origins=origins,
                allow_unverified_tls=data.allow_unverified_tls,
                allow_scripts=data.allow_scripts,
                editors_may_use=data.editors_may_use,
                created_by=username,
                updated_by=username,
            ),
        )
        agent_ids = set(data.agent_ids)
        await StoredSecretCoreService._hold_agents(
            db, agent_ids, allow_scripts=data.allow_scripts
        )
        await StoredSecretCRUD.set_agents(db, secret.id, agent_ids)
        await StoredSecretCRUD.save(db, secret)
        StoredSecretCoreService._log("created", secret, username)
        return await StoredSecretCoreService.get_secret(db, secret.id)

    @staticmethod
    async def update_secret(
        db: AsyncSession,
        username: str,
        secret_id: UUID,
        data: StoredSecretUpdate,
        *,
        drawn: str | None = None,
    ) -> StoredSecretView:
        """Change a secret; its agents take the change at their next heartbeat.
        `drawn` is what a form of it showed as it was opened (`shown`): the form sends
        every setting, so saved over a later change it would undo it.

        Raises:
            StaleFormException: The secret changed since.
            CheckBusyException: A long write of checks that use it is running.
            SecretNotFoundException: No such secret.
            ValidationException: As `create_secret`, or it would go somewhere new and
                its value was not sent with the change.
        """
        secret = await StoredSecretCRUD.hold_to_change(db, secret_id)
        if secret is None:
            raise SecretNotFoundException(secret_id)
        if drawn is not None and drawn != StoredSecretCoreService.shown(
            *await StoredSecretCoreService._views(db, [secret])
        ):
            raise StaleFormException(
                "This secret changed since the form was opened, so nothing was saved: "
                "open it again"
            )
        if not data.model_fields_set:
            return await StoredSecretCoreService.get_secret(db, secret_id)
        changes = data.model_dump(exclude_unset=True, exclude={"secret_value"})
        agent_ids = changes.pop("agent_ids", None)
        if "origins" in changes:
            changes["origins"] = _origins(changes["origins"])
        wider = (
            set(changes.get("origins", ())) - set(secret.origins)
            or (changes.get("allow_unverified_tls") and not secret.allow_unverified_tls)
            or (changes.get("allow_scripts") and not secret.allow_scripts)
        )
        if wider and data.secret_value is None:
            raise ValidationException(
                "Send secret_value with a change that lets the secret go somewhere "
                "new: a new address, unverified TLS or scripts"
            )
        for field, value in changes.items():
            setattr(secret, field, value)
        _require_a_place(secret.origins, allow_scripts=secret.allow_scripts)
        if data.secret_value is not None:
            secret.value = data.secret_value.get_secret_value()
            secret.value_set_at = utc_now()
        secret.updated_by = username
        had = (await StoredSecretCRUD.agent_ids(db, [secret_id]))[secret_id]
        named = had if agent_ids is None else set(agent_ids)
        await StoredSecretCoreService._hold_agents(
            db, named, had, allow_scripts=secret.allow_scripts
        )
        await StoredSecretCRUD.set_agents(db, secret_id, named)
        await StoredSecretCRUD.save(db, secret)
        StoredSecretCoreService._log("changed", secret, username)
        return await StoredSecretCoreService.get_secret(db, secret_id)

    @staticmethod
    async def delete_secret(db: AsyncSession, username: str, secret_id: UUID) -> None:
        """Delete a secret no check refers to.

        Raises:
            SecretNotFoundException: No such secret.
            SecretInUseException: A check refers to it.
        """
        secret = await StoredSecretCRUD.hold_to_change(db, secret_id)
        if secret is None:
            raise SecretNotFoundException(secret_id)
        used = (await StoredSecretCRUD.check_counts(db, [secret_id])).get(secret_id, 0)
        if used:
            raise SecretInUseException(secret.name, used)
        StoredSecretCoreService._log("deleted", secret, username)
        await StoredSecretCRUD.delete(db, secret)

    @staticmethod
    def _log(what: str, secret: StoredSecret, username: str) -> None:
        logger.warning(
            "SECURITY AUDIT: A stored secret was %s",
            what,
            extra={
                "event": f"stored_secret_{what}",
                "entry_name": secret.name,
                "origins": secret.origins,
                "username": username,
            },
        )
