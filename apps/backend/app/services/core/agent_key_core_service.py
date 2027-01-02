"""
Agent key core service - an agent's own key, and the recovery secret that fetches another.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_key import new_agent_key
from app.core.bcrypt_secret import bcrypt_hash_threaded
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AuthorizationException,
    RecoverySecretRefusedException,
    ValidationException,
)
from app.core.rate_limit import CredentialAttempt
from app.core.recovery_secret import recovery_secret_matches
from app.core.telemetry import spanned
from app.crud.agent_crud import APPROVABLE_STATUSES, AgentCRUD
from app.models.agent_model import Agent
from app.models.enum_model import AgentApprovalStatus
from app.schemas.agent_schema import AgentOption
from app.services.core._agent_heartbeat import hold_run
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.job_core_service import JobCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.agent_key")


def _require_past_approval(agent: Agent) -> None:
    """Refuse a key for an agent awaiting approval: it speaks with its recovery
    secret alone, which a key would shut out, and approval makes its key."""
    if agent.approval_status in APPROVABLE_STATUSES:
        raise ValidationException(
            f"This agent is {agent.approval_status}: approve it, and it gets its key"
        )


class AgentKeyCoreService:
    """Issue, renew, recover and revoke an agent's own key."""

    @staticmethod
    @spanned(ids=("agent_id",))
    async def recover_agent_key(
        db: AsyncSession,
        agent_id: UUID,
        recovery_secret: str | None,
        attempt: CredentialAttempt,
    ) -> tuple[str, bool]:
        """Issue an active agent a fresh key, once it proves its recovery secret:
        the key, and whether the one it replaces was shown to a person.

        The caller has already proved the registration key, which every agent
        install shares; the secret, issued to this agent alone at registration,
        is what binds the recovery to it. An unknown agent, an agent registered
        before secrets existed (no hash), a missing secret and a wrong one are
        all refused the same way, after the same digest comparison.

        `attempt` is this recovery's check against its address's budget: a
        refused secret is counted, unless the agent is known and has no secret
        on record, and nothing else is, so an agent recovering with the right
        credentials never spends the budget.

        Raises:
            RecoverySecretRefusedException: If the agent and secret do not
                match (marked, so the agent registers again)
            AuthorizationException: If the agent is not active
        """
        refused = False
        try:
            # Locked to the end of the transaction, so a revoke never commits
            # between this check of the secret and the key it issues: the
            # revoke waits, then clears that key too.
            await AgentCRUD.lock(db, agent_id)
            agent = await AgentCRUD.get_by_id(db, agent_id)
            stored = agent.recovery_secret_hash if agent is not None else None
            if agent is None or not recovery_secret_matches(stored, recovery_secret):
                # A known agent with no secret on record (a revoke voided it,
                # or it registered before secrets) has nothing left to guess:
                # its refusal spends no budget, so revoking a fleet behind one
                # address never locks that address's recoveries out.
                refused = agent is None or stored is not None
                logger.warning(
                    "SECURITY AUDIT: Agent key recovery refused",
                    extra={
                        "event": "agent_key_recovery_refused",
                        "agent_id": str(agent_id),
                        "agent_known": agent is not None,
                        "secret_presented": bool(recovery_secret),
                        "secret_on_record": bool(stored),
                    },
                )
                raise RecoverySecretRefusedException(
                    "Invalid agent recovery credentials"
                )
            if agent.approval_status != "active":
                logger.warning(
                    "SECURITY AUDIT: Agent key recovery refused",
                    extra={
                        "event": "agent_key_recovery_refused",
                        "agent_id": str(agent_id),
                        "approval_status": agent.approval_status,
                    },
                )
                raise AuthorizationException(
                    "Agent must be active to recover key. "
                    f"Current status: {agent.approval_status}"
                )
            replaced_shown = agent.api_key_shown_at is not None
            _, new_key = await AgentKeyCoreService.regenerate_agent_key(
                db, agent_id, shown=False
            )
        finally:
            attempt.settle(refused=refused)
        logger.warning(
            "SECURITY AUDIT: Agent key recovered",
            extra={"event": "agent_key_recovered", "agent_id": str(agent_id)},
        )
        return new_key, replaced_shown

    @staticmethod
    @spanned(ids=("agent_id",))
    async def can_recover_key(db: AsyncSession, agent_id: UUID) -> bool:
        """Whether the agent's install can fetch a key the server issues it
        now: only an active agent holding a recovery secret the server still
        has on record (a revoke voids it; an agent registered before secrets
        has none; recover-key refuses an agent that is not active).

        Raises:
            AgentNotFoundException: If agent not found
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        return (
            bool(agent.recovery_secret_hash)
            and agent.approval_status == AgentApprovalStatus.ACTIVE
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def generate_agent_key(
        db: AsyncSession, agent_id: UUID
    ) -> tuple[AgentOption, str]:
        """
        Generate initial API key for agent (if none exists).

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Tuple of (agent, plaintext_key)

        Raises:
            AgentNotFoundException: If agent not found
            ValidationException: If the agent awaits approval
            ValueError: If agent already has a key
        """

        # Raises AgentNotFoundException for an unknown agent.
        _require_past_approval(await AgentCoreService.get_agent_by_id(db, agent_id))

        new_key = new_agent_key()
        key_hash = await bcrypt_hash_threaded(new_key)

        # Claimed in one statement that only matches an agent with no key, so two
        # concurrent requests cannot both issue one (the loser's key would be dead).
        agent = await AgentCRUD.claim_initial_api_key(db, agent_id, key_hash, utc_now())
        if agent is None:
            raise ValueError("Agent already has an API key. Use regenerate instead.")
        logger.info(
            "Generated initial API key for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent), new_key

    @staticmethod
    @spanned(ids=("agent_id",))
    async def regenerate_agent_key(
        db: AsyncSession, agent_id: UUID, *, shown: bool = True
    ) -> tuple[AgentOption, str]:
        """
        Regenerate API key for agent (revokes old key).

        Args:
            db: Database session
            agent_id: Agent UUID
            shown: Whether a person is shown it; False when the agent fetches it

        Returns:
            Tuple of (agent, plaintext_key)

        Raises:
            AgentNotFoundException: If agent not found
            ValidationException: If the agent awaits approval
        """

        # Locked and read as stored now, so a revoke committed meanwhile is
        # never written over with this session's older copy of the row.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        _require_past_approval(agent)

        # Generate new key
        new_key = new_agent_key()
        key_hash = await bcrypt_hash_threaded(new_key)

        # Revoke old key and set new one
        agent.take_key(key_hash, utc_now(), shown=shown)

        await JobCoreService.fail_jobs_of_held_agent(db, agent_id)
        await AgentCRUD.save_agent(db, agent)
        logger.info(
            "Regenerated API key for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent), new_key

    @staticmethod
    @spanned(ids=("agent_id",))
    async def revoke_agent_key(db: AsyncSession, agent_id: UUID) -> AgentOption:
        """
        Revoke the agent's API key and its recovery secret (clears both hashes).

        Unlike a regenerate, which leaves the secret so the agent recovers its
        new key by itself, a revoke ends this install: with no secret on
        record neither a heartbeat nor recover-key accepts the one it holds
        (or any copy of it), so it must register again for an operator to
        approve. The void is recorded (`recovery_secret_voided_at`): a pending
        agent revoked this way is spoken for by no credential.

        Args:
            db: Database session
            agent_id: Agent UUID

        Returns:
            Updated agent

        Raises:
            AgentNotFoundException: If agent not found
        """
        # Locked: a key recovery in flight finishes first, and its key is
        # cleared here with the rest.
        await AgentCRUD.lock(db, agent_id)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)

        await hold_run(db, agent, utc_now())
        # Clear the key and the secret that would recover another
        agent.api_key_hash = None
        agent.api_key_created_at = None
        agent.api_key_last_used = None
        agent.recovery_secret_hash = None
        # Recorded: the row shows its secret was voided, not never issued.
        if agent.recovery_secret_voided_at is None:
            agent.recovery_secret_voided_at = utc_now()

        # The install registers again as a new agent, so nothing runs this
        # row's waiting jobs either.
        await JobCoreService.fail_jobs_of_held_agent(db, agent_id, pending_too=True)
        await AgentCRUD.save_agent(db, agent)
        logger.info(
            "Revoked API key and recovery secret for agent",
            extra={"agent_id": str(agent_id)},
        )

        return AgentOption.model_validate(agent)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def note_key_used(db: AsyncSession, agent_id: UUID) -> None:
        """Note that a request came with the agent's own key, for the pages that show
        when it last did. A request that writes does it last, since it holds the
        agent's row, and a report before it queues its results, which can wait for
        another of the agent's; a heartbeat writes it with the rest of what it says,
        and a fetch of its checks, which only reads, leaves it to that. While another
        write holds the row it is left to the agent's next request. With
        authentication off no key is checked, and none noted."""
        if settings.security.auth_enabled:
            await AgentCRUD.note_key_used(db, agent_id, utc_now())
