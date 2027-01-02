"""
Stored secrets view service - the secrets page and the form that makes or changes one.

No context holds a value: the form's field is always empty.
"""

from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.models.enum_model import AgentApprovalStatus
from app.schemas.auth_schema import AuthedUser
from app.schemas.stored_secret_schema import (
    StoredSecretCreate,
    StoredSecretUpdate,
    StoredSecretView,
)
from app.services.core.stored_secret_core_service import StoredSecretCoreService

# More secrets than one page of the settings shows in a card each.
_SHOWN = 200


class StoredSecretsViewService:
    """Context and form handling for stored secrets."""

    @staticmethod
    @spanned()
    async def _agents(db: AsyncSession, chosen: set[UUID]) -> list[dict[str, Any]]:
        """Every agent that takes checks, as a box to tick: the name, and what tells
        two agents of one name apart."""
        return [
            {
                "id": str(agent.id),
                "name": agent.agent_name or str(agent.id),
                "detail": " · ".join(
                    filter(
                        None,
                        (
                            agent.hostname,
                            str(agent.id)[:8],
                            None
                            if agent.approval_status == AgentApprovalStatus.ACTIVE
                            else agent.approval_status,
                        ),
                    )
                ),
                "checked": agent.id in chosen,
            }
            for agent in await StoredSecretCoreService.agents_to_choose(db, chosen)
        ]

    @staticmethod
    @spanned()
    async def build_page_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The page: every secret, each with what it may do."""
        page = await StoredSecretCoreService.list_secrets(db, page=1, per_page=_SHOWN)
        names = {
            agent["id"]: agent["name"]
            for agent in await StoredSecretsViewService._agents(
                db, {i for secret in page.items for i in secret.agent_ids}
            )
        }
        return {
            "current_user": current_user,
            "secrets": [
                {
                    "secret": secret,
                    "agents": [names.get(str(i), str(i)) for i in secret.agent_ids],
                    "edit_url": request.url_for(
                        "secrets.edit", secret_id=secret.id
                    ).path,
                    "delete_url": request.url_for(
                        "secrets.delete", secret_id=secret.id
                    ).path,
                }
                for secret in page.items
            ],
            "total": page.total,
            "page_title": "Settings - Secrets",
            "new_url": request.url_for("secrets.new").path,
        }

    @staticmethod
    @spanned()
    async def _form(
        db: AsyncSession, action: str, secret: StoredSecretView | None
    ) -> dict[str, Any]:
        chosen = set(secret.agent_ids) if secret else set()
        return {
            "is_edit": secret is not None,
            "action": action,
            "drawn": secret.shown() if secret else "",
            "name": secret.name if secret else "",
            "description": (secret.description if secret else None) or "",
            "origins": "\n".join(secret.origins) if secret else "",
            "agents": await StoredSecretsViewService._agents(db, chosen),
            "allow_unverified_tls": bool(secret and secret.allow_unverified_tls),
            "allow_scripts": bool(secret and secret.allow_scripts),
            "editors_may_use": bool(secret and secret.editors_may_use),
        }

    @staticmethod
    @spanned()
    async def build_new_context(
        db: AsyncSession, request: Request, current_user: AuthedUser
    ) -> dict[str, Any]:
        """The empty form."""
        return {
            "current_user": current_user,
            "form": await StoredSecretsViewService._form(
                db, request.url_for("secrets.create").path, None
            ),
        }

    @staticmethod
    @spanned(ids=("secret_id",))
    async def build_edit_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, secret_id: UUID
    ) -> dict[str, Any]:
        """The form of one secret (raises SecretNotFoundException)."""
        secret = await StoredSecretCoreService.get_secret(db, secret_id)
        return {
            "current_user": current_user,
            "form": await StoredSecretsViewService._form(
                db, request.url_for("secrets.update", secret_id=secret_id).path, secret
            ),
        }

    @staticmethod
    @spanned()
    async def create(
        db: AsyncSession, current_user: AuthedUser, name: str, form: dict[str, Any]
    ) -> None:
        """Raises ValueError for a field no secret takes."""
        await StoredSecretCoreService.create_secret(
            db, current_user.username, StoredSecretCreate(name=name, **form)
        )

    @staticmethod
    @spanned(ids=("secret_id",))
    async def update(
        db: AsyncSession,
        current_user: AuthedUser,
        secret_id: UUID,
        form: dict[str, Any],
        drawn: str,
    ) -> None:
        """Save the form as it was drawn from the secret that showed `drawn`. Raises
        ValueError for a field no secret takes."""
        if not form["agent_ids"]:
            secret = await StoredSecretCoreService.get_secret(db, secret_id)
            if secret.agent_ids:
                raise ValueError("Choose at least one agent")
            # Its agents are gone, which is no reason to refuse another change.
            form = {key: value for key, value in form.items() if key != "agent_ids"}
        await StoredSecretCoreService.update_secret(
            db,
            current_user.username,
            secret_id,
            StoredSecretUpdate(**form),
            drawn=drawn,
        )

    @staticmethod
    @spanned(ids=("secret_id",))
    async def delete(
        db: AsyncSession, current_user: AuthedUser, secret_id: UUID
    ) -> None:
        """Raises SecretInUseException while a check refers to it."""
        await StoredSecretCoreService.delete_secret(
            db, current_user.username, secret_id
        )
