"""Whether a check may use the stored secrets it refers to.

One judgement, asked twice. As a check is saved (`judge_use`), by whom it is and what
the check would do: a refusal says why, and what is allowed is recorded for the check.
As an agent is served (`given_secrets`), by what the check, the secret and the agent are
by then: a value is sent only for a use that was judged, to an agent only itself can
speak for, and one withheld carries the reason, which is what the check then reports.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AuthorizationException, ValidationException
from app.core.secret_use import (
    SecretUse,
    require_references_placed,
)
from app.crud.stored_secret_crud import StoredSecretCRUD
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.enum_model import CheckType
from app.models.stored_secret_model import StoredSecret
from app.schemas.check_judging_schema import Judging
from app.schemas.check_schema import AgentSecret, CheckCreate
from app.schemas.secret_use_schema import CheckUse, JudgedUse
from app.services.core._agent_features import judges
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.shared.agent_protocol import FEATURE_SECRETS
from app.shared.logger import get_logger
from app.shared.secret_reference import Origin

logger = get_logger("luxswirl.services.secret_use")

# How many agents a refusal names.
_NAMED = 5

AUTH_OFF = "Secrets are kept only while the server checks who is asking: turn authentication on"


def _origin(text: str) -> Origin | None:
    """A stored address as it is compared; None for one that reads as none, which no
    check's address is."""
    try:
        return Origin.parse(text)
    except ValueError:
        return None


def _place_refusal(use: SecretUse, secret: StoredSecret) -> str | None:
    """Why `secret` may not go where a check would send it, or None."""
    if use.by_script and not secret.allow_scripts:
        return (
            f"The secret {secret.name} is not given to scripts: an admin allows that on "
            "the secret"
        )
    allowed = {read for text in secret.origins if (read := _origin(text)) is not None}
    for origin in use.origins:
        if origin not in allowed:
            return (
                f"The secret {secret.name} may not be sent to {origin}: an admin adds "
                "that to the secret's addresses, sending its value again"
            )
    if use.unverified and not secret.allow_unverified_tls:
        return (
            f"The secret {secret.name} is sent only over TLS that proves who answers, "
            "and this check asks for less: have the check verify the certificate, or an "
            "admin allows unverified TLS on the secret, sending its value again"
        )
    return None


def agent_refusal(agent: Agent) -> str | None:
    """Why no secret is given to `agent`, whatever the secret says, or None."""
    if not settings.security.auth_enabled:
        return AUTH_OFF
    if agent.recovery_secret_hash is None:
        return (
            "This agent cannot prove its key is its own (it registered with an early "
            "release, or its key was revoked): let it register again, and approve it"
        )
    if agent.api_key_shown_at is not None:
        return (
            "A person was shown this agent's key, and whoever has it reads what the "
            "agent is given: the agent gets a key of its own at its next heartbeat"
        )
    return None


async def scripts_refusal(db: AsyncSession, agent: Agent) -> str | None:
    """Why a secret kept from scripts is not given to `agent`, or None: one that runs a
    synthetic check, whose script reads whatever the agent holds. Asked in the middle of
    a save, so it reloads nothing: a reload would drop what is not written yet."""
    if not await AgentAssignmentCoreService.runs_scripts(db, agent):
        return None
    return (
        f"The agent {agent.agent_name or agent.id} runs synthetic checks, whose scripts "
        "could read the secret and send it anywhere"
    )


async def _named_secrets(
    db: AsyncSession, before: Collection[SecretUse], after: Collection[SecretUse]
) -> dict[str, StoredSecret]:
    """The secrets named, held as they are until the save ends.

    Raises:
        ValidationException: There is none of a name the check would refer to.
    """
    secrets = await StoredSecretCRUD.hold_named(
        db, {use.name for use in (*before, *after)}
    )
    missing = [use.name for use in after if use.name not in secrets]
    if missing:
        raise ValidationException(
            f"There is no secret named {', '.join(missing)}: an admin makes it first"
        )
    return secrets


async def _require_agents(
    db: AsyncSession, secrets: Collection[StoredSecret], agents: Sequence[Agent]
) -> None:
    """Refuse a check that would run where a secret of it may not be.

    Raises:
        ValidationException: It names the agents, and says what to change.
    """
    named = await StoredSecretCRUD.agent_ids(db, [secret.id for secret in secrets])
    for secret in secrets:
        others = [agent for agent in agents if agent.id not in named[secret.id]]
        if others:
            names = ", ".join(a.agent_name or str(a.id) for a in others[:_NAMED])
            more = f" and {len(others) - _NAMED} more" if len(others) > _NAMED else ""
            raise ValidationException(
                f"The secret {secret.name} is not given to these agents, which would "
                f"run the check: {names}{more}. An admin adds them to the secret's "
                "agents, or the check runs on another"
            )
    kept = [secret.name for secret in secrets if not secret.allow_scripts]
    for agent in agents if kept else ():
        if refused := await scripts_refusal(db, agent):
            raise ValidationException(
                f"The secret {kept[0]} is kept from scripts. {refused}. An admin turns "
                "on allow_scripts for the secret (on its form, Allow on agents that run "
                "synthetic checks), sending its value again, or the check runs on "
                "another agent"
            )


async def _approved(
    db: AsyncSession,
    used: Collection[SecretUse],
    secrets: Mapping[str, StoredSecret],
    check_id: UUID,
) -> JudgedUse:
    """What an admin's save of a check that changes nothing of its use says of it. A use
    withheld until an admin has read it becomes the admin's; any other keeps its record,
    since the form posts every setting whatever the save was for, and one that may not
    be served all the same is left as it is."""
    if any(
        use.name not in secrets or _place_refusal(use, secrets[use.name])
        for use in used
    ):
        return JudgedUse()
    judged = (await StoredSecretCRUD.judged(db, [check_id])).get(check_id, {})
    after = {
        secret.id: judged.get(secret.id, True) or not secret.editors_may_use
        for secret in (secrets[use.name] for use in used)
    }
    return JudgedUse() if after == judged else JudgedUse(after)


async def _judge_use(
    db: AsyncSession,
    after: CheckUse,
    *,
    before: CheckUse | None,
    agents: Sequence[Agent],
    actor_is_admin: bool,
    names_use: bool,
    check_id: UUID | None = None,
) -> JudgedUse:
    """Judge a save of a check that refers, or referred, to a secret, by the check as
    it would be stored. `agents` would run it. `names_use`: the save itself names a
    setting that decides the use, so an admin's says the use is theirs.

    A save that changes nothing of the use is not judged by it, so an editor still
    renames, schedules or pauses a check whose secret is closed to them, and an admin
    one whose address the secret no longer names.

    Raises:
        AuthorizationException: A secret closed to editors, and the actor is one.
        ValidationException: A secret that is missing, a place or an agent it may not
            go to, or a reference where none may be.
    """
    changes = before is None or not after.sends_as(before)
    try:
        if changes:
            require_references_placed(
                after.check_type, after.target, after.config, after.script_code
            )
        used = after.uses()
    except ValueError as e:
        if not changes:
            return JudgedUse()
        raise ValidationException(str(e)) from e
    try:
        had = before.uses() if before else ()
    except ValueError:
        had = ()
    if not used and not had:
        return JudgedUse()
    if changes and used and not settings.security.auth_enabled:
        raise ValidationException(AUTH_OFF)
    secrets = await _named_secrets(db, had, used if changes else ())
    closed = sorted(name for name, s in secrets.items() if not s.editors_may_use)
    if changes and closed and not actor_is_admin:
        raise AuthorizationException(
            "Only an admin sets how a check uses the secret "
            f"{', '.join(closed)}: an editor may change its name, schedule and tags"
        )
    referred = [secrets[use.name] for use in used if use.name in secrets]
    await _require_agents(db, referred, agents)
    if not changes:
        if check_id is None or not (names_use and actor_is_admin):
            return JudgedUse()
        return await _approved(db, used, secrets, check_id)
    for use in used:
        refusal = _place_refusal(use, secrets[use.name])
        if refusal:
            raise ValidationException(refusal)
    logger.info(
        "SECURITY AUDIT: A check's use of stored secrets was set",
        extra={
            "event": "check_secret_use_set",
            "check_id": str(check_id) if check_id else None,
            "names": sorted(use.name for use in used),
            "by_admin": actor_is_admin,
        },
    )
    return JudgedUse({secret.id: actor_is_admin for secret in referred})


async def _runners(db: AsyncSession, judged: Judging) -> Sequence[Agent]:
    """The agents a check would run on, when it needs any to hold a secret."""
    return await judges(db, judged) if FEATURE_SECRETS in judged.needed else ()


async def judge_new(
    db: AsyncSession,
    data: CheckCreate,
    config: Mapping[str, Any],
    judged: Judging,
    *,
    actor_is_admin: bool,
) -> JudgedUse:
    """Judge a new check of this `check_config`. Raises as `_judge_use` does."""
    return await _judge_use(
        db,
        CheckUse(CheckType(data.check_type), data.target, config, data.script_code),
        before=None,
        agents=await _runners(db, judged),
        actor_is_admin=actor_is_admin,
        names_use=True,
    )


async def judge_change(
    db: AsyncSession,
    check: Check,
    changes: Mapping[str, Any],
    before: CheckUse,
    placed: tuple[Judging, Judging],
    *,
    actor_is_admin: bool,
    names_config: bool,
) -> JudgedUse:
    """Judge a change of a held `check` whose `check_config` is changed already, and its
    columns not yet; `placed` is where it ran and would run. Raises as `_judge_use`
    does."""
    ran, runs = placed
    after = CheckUse(
        CheckType(changes.get("check_type", check.check_type)),
        changes.get("target", check.target),
        dict(check.check_config or {}),
        changes.get("script_code", check.script_code),
    )
    return await _judge_use(
        db,
        after,
        before=before,
        # The agents a check runs on already are asked again when it would use another
        # secret, or the same one another way.
        agents=(
            await _runners(db, runs)
            if runs != ran or not after.sends_as(before)
            else ()
        ),
        actor_is_admin=actor_is_admin,
        names_use=names_config or bool({"target", "check_type"} & changes.keys()),
        check_id=check.id,
    )


async def judge_move(db: AsyncSession, check: Check, moved: Judging) -> None:
    """Judge a check moved to another agent and otherwise as it is.

    Raises:
        ValidationException: A secret of it is not given to the agent.
    """
    use = CheckUse.of(check)
    await _judge_use(
        db,
        use,
        before=use,
        agents=await _runners(db, moved),
        actor_is_admin=False,
        names_use=False,
    )


async def record_use(db: AsyncSession, check_id: UUID, judged: JudgedUse) -> None:
    """Record what a save was judged to do, once its check is written."""
    if judged.references is not None:
        await StoredSecretCRUD.set_judged(db, check_id, judged.references)


def _refusal_for(
    use: SecretUse,
    secret: StoredSecret | None,
    judged: Mapping[UUID, bool],
    holds: bool,
    runs_scripts: bool,
) -> str | None:
    """Why the agent being served is not given the secret of `use`, or None."""
    if secret is None:
        return f"There is no secret named {use.name}"
    if secret.id not in judged:
        return (
            f"This check's use of the secret {use.name} was never judged. Save the "
            "check again"
        )
    if not judged[secret.id] and not secret.editors_may_use:
        return (
            f"The secret {use.name} is closed to editors, and one set how this check "
            "uses it: an admin saves the check to allow it"
        )
    if not holds:
        return f"The secret {use.name} is not given to this agent"
    if runs_scripts and not secret.allow_scripts:
        return (
            f"The secret {use.name} is not given to an agent that runs synthetic "
            "checks, whose scripts could read it: an admin turns on allow_scripts for "
            "the secret, sending its value again, or the check runs on another agent"
        )
    return _place_refusal(use, secret)


async def _given(
    db: AsyncSession,
    agent: Agent,
    uses: Mapping[UUID, tuple[SecretUse, ...]],
    judged: Mapping[UUID, Mapping[UUID, bool]] | None,
    *,
    by_admin: bool = False,
) -> dict[UUID, list[AgentSecret]]:
    """What `agent` is given of the secrets `uses` name, by check: each value, or why it
    is withheld. `judged` is what the saves recorded; without it every use was judged as
    it was asked for, `by_admin` or not."""
    if not uses:
        return {}
    secrets = await StoredSecretCRUD.named(
        db, {use.name for found in uses.values() for use in found}
    )
    named = await StoredSecretCRUD.agent_ids(db, [s.id for s in secrets.values()])
    whole = agent_refusal(agent)
    runs_scripts = any(not s.allow_scripts for s in secrets.values()) and bool(
        await AgentAssignmentCoreService.synthetic_checks_reaching(db, agent)
    )
    asked = {secret.id: by_admin for secret in secrets.values()}
    given: dict[UUID, list[AgentSecret]] = {}
    for check_id, found in uses.items():
        given[check_id] = []
        for use in found:
            secret = secrets.get(use.name)
            refused = whole or _refusal_for(
                use,
                secret,
                asked if judged is None else judged.get(check_id, {}),
                secret is not None and agent.id in named[secret.id],
                runs_scripts,
            )
            if refused or secret is None:
                logger.warning(
                    "A stored secret was withheld from an agent",
                    extra={
                        "agent_id": str(agent.id),
                        "check_id": str(check_id),
                        "entry_name": use.name,
                        "reason": refused,
                    },
                )
                given[check_id].append(AgentSecret(name=use.name, refused=refused))
                continue
            given[check_id].append(
                AgentSecret(
                    name=use.name,
                    value=secret.value,
                    origins=secret.origins,
                    allow_unverified_tls=secret.allow_unverified_tls,
                )
            )
    return given


async def given_secrets(
    db: AsyncSession, agent: Agent, checks: Sequence[Check]
) -> dict[UUID, list[AgentSecret]]:
    """What `agent` is given of the secrets `checks` refer to, by check."""
    uses: dict[UUID, tuple[SecretUse, ...]] = {}
    for check in checks:
        # swallowed-exceptions: a reference that does not read is given nothing, and the agent refuses the check itself, saying so
        try:
            found = CheckUse.of(check).uses()
        except ValueError:
            continue
        if found:
            uses[check.id] = found
    judged = await StoredSecretCRUD.judged(db, uses) if uses else {}
    return await _given(db, agent, uses, judged)


async def given_to_try(
    db: AsyncSession, agent: Agent, run_id: UUID, use: CheckUse, *, by_admin: bool
) -> list[AgentSecret]:
    """What `agent` is given to run a check once that is not saved. It was judged as it
    was asked for (`judge_new`), and is judged again on the secrets as they are now."""
    return (await _given(db, agent, {run_id: use.uses()}, None, by_admin=by_admin)).get(
        run_id, []
    )


async def require_scripts_may_run(db: AsyncSession, agent: Agent) -> None:
    """Refuse to run a script when asked on an agent that holds a secret no script may
    read. A saved check has the secret withheld from the agent's next list on, but a run
    that is asked for goes before it, and would find the value there.

    Raises:
        ValidationException: It names the secrets' setting, and none of them.
    """
    if await StoredSecretCRUD.any_kept_from_scripts(db, agent.id):
        raise ValidationException(
            "This agent is given secrets that scripts may not read, so no script is "
            "run on it when asked: use an agent of its own for synthetic checks, or allow "
            "scripts on those secrets"
        )
