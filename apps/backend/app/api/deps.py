"""Typed FastAPI dependency aliases for the JSON API surface.

Split from the old `app/core/auth_deps.py` by SURFACE, which is the point: the
bare and `_Web` dependencies differ in how they REFUSE, and that difference is
the contract of the surface, not a style choice.

- these (API): raise `HTTPException` 401/403, so a programmatic client gets a
  status it can branch on.
- `app/web/deps` (web): raise a redirect to `/login` or `/`, so a browser lands on a
  page instead of a JSON body in an HTMX swap target.

Keeping both sets in one module lets a web page answer a JSON 403 and an API
route answer a redirect. Apart, a router importing from the wrong module reads
wrong at the import line.

Home per FLEET-LAYOUT-STANDARD §2: `app/api/deps` for API dependency aliases.
"""

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.audit_middleware import mark_authenticated
from app.core.api_credential import bearer_value, refusal
from app.core.authorization import scope_grants
from app.core.config import settings
from app.core.exceptions import AgentNotFoundException
from app.core.heartbeat_group_key import group_key_digest
from app.core.heartbeat_token import heartbeat_digest
from app.core.query_params import TestedCheckFilter
from app.core.rate_limit import (
    CredentialAttempt,
    admin_known_tokens,
    admin_token_calls,
    count_group_ping,
    count_ping,
    count_ping_guess,
    limiter,
    registration_rate_limit,
    reserve_key_recovery_attempt,
)
from app.core.request_helpers import client_address, client_ip_from_request
from app.core.security import (
    authenticate_heartbeat,
    verify_agent_token,
    verify_recovery_registration_key,
    verify_registration_token,
)
from app.core.token_gate import TokenGate, TooManyCalls
from app.db import Conditions, conditions_of, get_db, worker_session
from app.models.enum_model import UptimeGroupBy, UserRole
from app.schemas.admin_check_schema import AdminBulkCreate, AdminBulkModify
from app.schemas.agent_schema import AgentHeartbeat, AgentRegisterRequest
from app.schemas.api_token_schema import ApiPrincipal
from app.schemas.check_artifact_schema import CheckArtifactCreate
from app.schemas.check_result_schema import AgentReportSubmission
from app.schemas.heartbeat_group_schema import SAID_BY_A_CALL
from app.schemas.uptime_report_schema import UptimeReportQuery
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_run_core_service import CheckRunCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from app.services.core.job_core_service import JobCoreService

# ── The agent protocol: the agent's own key, or the registration key ─────────
#
# Each dependency that checks a key carries the route's rate limit itself.
# FastAPI resolves dependencies before the handler, so a limit on the handler
# never sees a request refused here: the key could be guessed without limit.
# Limited here, every call counts, the refused ones included.


@limiter.limit(registration_rate_limit)
async def require_registration_key(
    request: Request,
    registration: AgentRegisterRequest,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> AgentRegisterRequest:
    """The registration, once the caller has presented a valid registration key.

    The body is declared here, as for heartbeats and reports: a malformed one
    is refused before the limit counts it or the key is checked. An agent that
    names no address of its own is given the one its request came from.
    """
    await verify_registration_token(authorization, db)
    if registration.ip_address is None:
        registration.ip_address = client_address(request)
    return registration


# A registration authenticated by the registration key.
KeyedRegistration = Annotated[AgentRegisterRequest, Depends(require_registration_key)]


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_recovery_registration_key(
    request: Request,
    agent_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> CredentialAttempt:
    """The recovery's credential check, counted, once a key recovery for
    `agent_id` has presented a valid registration key; a refusal is audited.

    Only refused recoveries spend the registration budget of the caller's
    address (`reserve_key_recovery_attempt`): past it, the recovery answers 429
    without checking anything. A refused registration key is counted here;
    core checks the agent's own recovery secret, the other half, and settles
    the attempt.
    """
    attempt = reserve_key_recovery_attempt(client_ip_from_request(request))
    if isinstance(attempt, int):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many refused key recoveries",
            headers={"Retry-After": str(attempt)},
        )
    try:
        await verify_recovery_registration_key(agent_id, authorization, db)
    except HTTPException:
        attempt.settle(refused=True)
        raise
    except BaseException:
        attempt.settle(refused=False)
        raise
    return attempt


# A key recovery authenticated by the registration key (path parameter
# agent_id), and its attempt, for core to settle once the secret is checked.
RecoveryRegistrationKeyRequired = Annotated[
    CredentialAttempt, Depends(require_recovery_registration_key)
]


@dataclass(frozen=True)
class VerifiedAgent:
    """The agent that authenticated a request with its own key, and the key
    hash that key was checked against.

    The check ran on a row read unlocked, before the route's work: core judges
    the agent again on its row as stored now, with this hash
    (`AgentCoreService.require_still_admitted`), so a revoke, a regenerate or
    a disable that lands meanwhile is seen. Yields ids, not the row, so no ORM
    agent crosses the seam.
    """

    agent_id: UUID
    key_hash: str | None


@dataclass(frozen=True)
class OwnedJob:
    """A job, and the assigned agent that authenticated a request about it
    with the key hash its key was checked against, as in `VerifiedAgent`.
    Both None only with authentication off, when no key is checked."""

    job_id: UUID
    agent_id: UUID | None
    key_hash: str | None


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_job_owner(
    request: Request,
    job_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> OwnedJob:
    """`job_id`, once the job's assigned agent has proved its own key.

    Only the agent the job is assigned to may report on it, with its
    agent-specific key (never the registration key). A job with no agent, or
    whose agent is gone or not yet approved, takes no results from anyone.
    Runs before the route body, so nothing is written for a caller that fails.
    """
    job = await JobCoreService.get_job(db, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Job not found: {job_id}"
        )
    if not settings.security.auth_enabled:
        return OwnedJob(job_id=job.id, agent_id=None, key_hash=None)
    agent = None
    if job.agent_id is not None:
        with contextlib.suppress(AgentNotFoundException):
            agent = await AgentCoreService.get_agent_by_id(db, job.agent_id)
    if agent is None or not agent.api_key_hash:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Job results are accepted only from the approved agent the job "
                "is assigned to, with its agent-specific key"
            ),
        )
    key_hash = agent.api_key_hash
    await verify_agent_token(agent, authorization)
    return OwnedJob(job_id=job.id, agent_id=agent.id, key_hash=key_hash)


# A job whose assigned agent authenticated this request.
AgentOwnedJobId = Annotated[OwnedJob, Depends(require_job_owner)]


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_agent(
    request: Request,
    agent_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> VerifiedAgent:
    """`agent_id`, once that agent has authenticated with its key and is approved."""
    # An agent with no row raises AgentNotFoundException: its 404 is marked
    # agent-unknown (`AgentProtocolRoute`), and the agent registers again.
    agent = await AgentCoreService.get_agent_by_id(db, agent_id)
    key_hash = agent.api_key_hash
    await verify_agent_token(agent, authorization)
    return VerifiedAgent(agent_id=agent.id, key_hash=key_hash)


# The agent that authenticated this request (query parameter agent_id).
AuthenticatedAgentId = Annotated[VerifiedAgent, Depends(require_agent)]


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_agent_in_own_session(
    request: Request,
    agent_id: UUID,
    authorization: Annotated[str | None, Header()] = None,
) -> VerifiedAgent:
    """`agent_id`, as `require_agent`, judged in a session closed before the route
    runs: for a route the server holds open, which would hold a connection too."""
    async with worker_session() as db:
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        key_hash = agent.api_key_hash
        await verify_agent_token(agent, authorization)
        await AgentKeyCoreService.note_key_used(db, agent.id)
        return VerifiedAgent(agent_id=agent.id, key_hash=key_hash)


AuthenticatedAgentIdNoSession = Annotated[
    VerifiedAgent, Depends(require_agent_in_own_session)
]


@dataclass(frozen=True)
class OwnedCheckRun:
    """A check run, and the agent it was handed to, which authenticated the request
    (`VerifiedAgent`)."""

    run_id: UUID
    agent_id: UUID
    key_hash: str | None


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_check_run_owner(
    request: Request,
    run_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> OwnedCheckRun:
    """`run_id`, once the agent it was handed to has proved its own key."""
    agent_id = await CheckRunCoreService.agent_of(db, run_id)
    if agent_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Check run not found: {run_id}",
        )
    agent = await AgentCoreService.get_agent_by_id(db, agent_id)
    key_hash = agent.api_key_hash
    await verify_agent_token(agent, authorization)
    return OwnedCheckRun(run_id=run_id, agent_id=agent_id, key_hash=key_hash)


# A check run whose agent authenticated this request.
AgentOwnedCheckRun = Annotated[OwnedCheckRun, Depends(require_check_run_owner)]


@dataclass(frozen=True)
class HeartbeatSender:
    """A heartbeat and who sent it, once authenticated, and with which key."""

    heartbeat: AgentHeartbeat
    agent_id: UUID
    using_agent_key: bool
    # The key hash the agent's key was checked against, so core can tell a
    # key changed (revoked, regenerated) since: None when no key was used.
    verified_key_hash: str | None
    # Likewise the recovery secret's hash, when the secret authenticated the
    # heartbeat (a revoke voids it): None when no secret was used.
    verified_secret_hash: str | None


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_heartbeat_sender(
    request: Request,
    heartbeat: AgentHeartbeat,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
    recovery_secret: Annotated[
        str | None, Header(alias="X-Agent-Recovery-Secret")
    ] = None,
) -> HeartbeatSender:
    """The heartbeat's agent, authenticated by its own key or, while it has
    none, by its recovery secret (`authenticate_heartbeat`).

    The body is declared here only: a second declaration on the route would be
    validated again, and each error reported twice. Yields the parsed heartbeat,
    the id and which key was used; core loads the agent itself. An agent that
    names no address of its own is given the one its heartbeat came from.
    """
    agent = await AgentCoreService.get_agent_by_id(db, heartbeat.agent_id)
    verified_key_hash = agent.api_key_hash
    verified_secret_hash = agent.recovery_secret_hash
    using_agent_key = await authenticate_heartbeat(
        agent, authorization, recovery_secret, client_ip_from_request(request)
    )
    used_secret = not using_agent_key and recovery_secret is not None
    if heartbeat.ip_address is None:
        heartbeat.ip_address = client_address(request)
    return HeartbeatSender(
        heartbeat=heartbeat,
        agent_id=agent.id,
        using_agent_key=using_agent_key,
        verified_key_hash=verified_key_hash if using_agent_key else None,
        verified_secret_hash=verified_secret_hash if used_secret else None,
    )


AuthenticatedHeartbeat = Annotated[HeartbeatSender, Depends(require_heartbeat_sender)]


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_reporting_agent(
    request: Request,
    report: AgentReportSubmission,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> VerifiedAgent:
    """The report's agent, authenticated by its OWN key.

    Check results are accepted only with the agent-specific key, never the
    registration key, so one agent cannot submit results as another. Runs
    before the route body, so nothing is written for a caller that fails.
    """
    # An agent with no row raises AgentNotFoundException: its 404 is marked
    # agent-unknown (`AgentProtocolRoute`), and the agent registers again.
    agent = await AgentCoreService.get_agent_by_id(db, report.agent_id)
    if not agent.api_key_hash:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Agent must be approved and have agent-specific key to submit "
                "check results"
            ),
        )
    key_hash = agent.api_key_hash
    await verify_agent_token(agent, authorization)
    return VerifiedAgent(agent_id=agent.id, key_hash=key_hash)


# The agent whose own key authenticated this report.
ReportingAgentId = Annotated[VerifiedAgent, Depends(require_reporting_agent)]


@limiter.limit(settings.security.agent_api_rate_limit)
async def require_uploading_agent(
    request: Request,
    artifact: CheckArtifactCreate,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> VerifiedAgent:
    """The artifact's agent, authenticated by its OWN key, exactly as for reports.

    Never the registration key, so one agent cannot upload as another. Proves
    only WHO is uploading; whether the artifact's check is that agent's is the
    assignment rule core applies on create. Runs before the route body, so
    nothing is written for a caller that fails.
    """
    # An agent with no row raises AgentNotFoundException: its 404 is marked
    # agent-unknown (`AgentProtocolRoute`), and the agent registers again.
    agent = await AgentCoreService.get_agent_by_id(db, artifact.agent_id)
    if not agent.api_key_hash:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Agent must be approved and have agent-specific key to upload artifacts"
            ),
        )
    key_hash = agent.api_key_hash
    await verify_agent_token(agent, authorization)
    return VerifiedAgent(agent_id=agent.id, key_hash=key_hash)


# The agent whose own key authenticated this artifact upload.
UploadingAgentId = Annotated[VerifiedAgent, Depends(require_uploading_agent)]


# ── The admin API: a user's API token, with that user's role ─────────────────
#
# Every token is 32 random bytes, so a guess is not worth rate-limiting at the
# refusal. An authenticated request spends its token's one budget
# (`admin_token_calls`), whatever its route then answers. There is no
# auth-disabled mode here: a request with no token acts as nobody.
_admin_gate = TokenGate("admin-api", admin_token_calls, admin_known_tokens)


async def _look_up_api_token(token: str) -> ApiPrincipal | None:
    """Who the token acts as now, in a session of its own, committed before the route
    runs: in the route's transaction the stamp of the token's last use would hold its
    row for as long as the route takes."""
    async with worker_session() as own:
        return await ApiTokenCoreService.authenticate(own, token)


async def require_api_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    authorization: Annotated[str | None, Header()] = None,
) -> ApiPrincipal:
    """The user whose unrevoked, unexpired API token authenticated this request.

    Looked up at every request, one of the token's at a time and once its budget has
    room (`TokenGate`); one that waits holds no database connection. The route's own
    transaction is judged by the token again as it commits (`db`, which takes no
    connection here).

    The request is marked for its audit row (`app/api/audit_middleware.py`), so
    every authenticated call is recorded, whatever its route answers. One past
    the token's budget is refused (429) before it is marked: it writes no row.
    """
    token = bearer_value(authorization)
    principal = None
    if token:
        client = client_ip_from_request(request)
        try:
            principal = await _admin_gate.admit(token, client, _look_up_api_token)
        except TooManyCalls as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=str(exc),
                headers={"Retry-After": str(exc.wait)},
            ) from exc
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=refusal(authorization, token),
            headers={"WWW-Authenticate": "Bearer"},
        )
    mark_authenticated(request, principal)
    ApiTokenCoreService.hold_to_token(db, principal)
    return principal


async def require_api_editor(
    principal: Annotated[ApiPrincipal, Depends(require_api_user)],
) -> ApiPrincipal:
    """An API token whose user is an editor or an admin."""
    if principal.user.role not in (UserRole.ADMIN, UserRole.EDITOR):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Editor or Admin access required",
        )
    return principal


async def require_api_admin(
    principal: Annotated[ApiPrincipal, Depends(require_api_user)],
) -> ApiPrincipal:
    """An API token whose user is an admin."""
    if principal.user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required"
        )
    return principal


async def what_let_the_admin_in(
    _admin: Annotated[ApiPrincipal, Depends(require_api_admin)],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Conditions:
    """What the request's commits are judged by, for a route that takes no session of
    its own: it waits on a job, which commits in sessions that are the job's."""
    return conditions_of(db)


# Who an admin-API request acts as, by the role its route requires.
ApiUser = Annotated[ApiPrincipal, Depends(require_api_user)]
ApiEditor = Annotated[ApiPrincipal, Depends(require_api_editor)]
ApiAdmin = Annotated[ApiPrincipal, Depends(require_api_admin)]


# ── The admin API's scope gate: a token's scopes narrow its user's role ──────
#
# Each admin router names its scope family (app/core/authorization/scopes.py).
# A read (GET, HEAD) needs `<family>:read`; any other method needs
# `<family>:write`, or `<family>:admin` on a router every route of which is an
# admin's. The role dependency on the route still applies: a scope never
# widens what the user's role allows.

_READ_METHODS = frozenset({"GET", "HEAD"})


def require_scope(
    family: str, *, admin_writes: bool = False
) -> Callable[..., Awaitable[None]]:
    """The dependency that refuses a token whose scopes do not grant the call."""

    async def require_token_scope(
        request: Request,
        principal: Annotated[ApiPrincipal, Depends(require_api_user)],
    ) -> None:
        if request.method in _READ_METHODS:
            action = "read"
        else:
            action = "admin" if admin_writes else "write"
        required = f"{family}:{action}"
        if not scope_grants(principal.scopes, required):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This API token's scopes do not grant {required}",
            )

    return require_token_scope


def require_scopes(*required: str) -> Callable[..., Awaitable[None]]:
    """A route's scopes beyond its router's family, for a call that reaches
    another family's data: creating checks from a job, deleting an agent with
    its checks, issuing an agent key (which reads the agent's checks)."""

    async def require_route_scopes(
        principal: Annotated[ApiPrincipal, Depends(require_api_user)],
    ) -> None:
        for scope in required:
            if not scope_grants(principal.scopes, scope):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"This API token's scopes do not grant {scope}",
                )

    return require_route_scopes


def _require_alert_assignment(principal: ApiPrincipal) -> None:
    """Refuse a token that may not assign alerts, by whatever body names one."""
    if not scope_grants(principal.scopes, "alerts:write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This API token's scopes do not grant alerts:write",
        )


async def require_bulk_create_scopes(
    data: AdminBulkCreate,
    principal: Annotated[ApiPrincipal, Depends(require_api_user)],
) -> AdminBulkCreate:
    """A bulk create, once the token may also assign the alerts it names.

    The body is declared here only, as for heartbeats: the route takes it from
    this dependency, so it is validated once.
    """
    if data.alert_ids:
        _require_alert_assignment(principal)
    return data


async def require_bulk_modify_scopes(
    data: AdminBulkModify,
    principal: Annotated[ApiPrincipal, Depends(require_api_user)],
) -> AdminBulkModify:
    """A bulk modify, once the token may also assign the alert it names."""
    if data.alert_id:
        _require_alert_assignment(principal)
    return data


async def require_tested_check_scope(
    principal: Annotated[ApiPrincipal, Depends(require_api_user)],
    check_id: TestedCheckFilter = None,
) -> UUID | None:
    """The check a test send is to carry, once the token may also read checks."""
    if check_id is not None and not scope_grants(principal.scopes, "checks:read"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This API token's scopes do not grant checks:read",
        )
    return check_id


async def require_uptime_report_scopes(
    asked: Annotated[UptimeReportQuery, Query()],
    principal: Annotated[ApiPrincipal, Depends(require_api_user)],
) -> UptimeReportQuery:
    """An uptime report, once the token may also read status pages where it is about
    them."""
    if asked.group_by == UptimeGroupBy.STATUS_PAGE and not scope_grants(
        principal.scopes, "status_pages:read"
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This API token's scopes do not grant status_pages:read",
        )
    return asked


# An uptime report by status page only for a token that may read those.
ScopedUptimeReport = Annotated[UptimeReportQuery, Depends(require_uptime_report_scopes)]
# The check a test send carries, if any, which the token may read.
ScopedTestedCheck = Annotated[UUID | None, Depends(require_tested_check_scope)]
# A bulk create whose alerts, if any, the token may assign.
ScopedBulkCreate = Annotated[AdminBulkCreate, Depends(require_bulk_create_scopes)]
# A bulk modify whose alert, if any, the token may assign.
ScopedBulkModify = Annotated[AdminBulkModify, Depends(require_bulk_modify_scopes)]


def unknown_heartbeat() -> HTTPException:
    """The one answer to every address that is no heartbeat's."""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="No heartbeat has this address"
    )


async def require_heartbeat_token(
    token: str,
    request: Request,
) -> str:
    """The token of the address called, once it is a heartbeat's: the whole
    credential of a job's call. Judged in a session closed before the route reads
    what the job sends, which takes as long as the job does.

    Only a wrong one counts against the caller's address, so a guesser never
    keeps the jobs behind the same address from being heard; a right one has its
    own count, since each call is a stored result.
    """
    async with worker_session() as db:
        known = await HeartbeatCoreService.is_address(db, token)
    wait = (
        count_ping(heartbeat_digest(token))
        if known
        else count_ping_guess(client_ip_from_request(request))
    )
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Called too often",
            headers={"Retry-After": str(wait)},
        )
    if not known:
        raise unknown_heartbeat()
    return token


# The token in the address a heartbeat's job calls (path parameter token).
HeartbeatToken = Annotated[str, Depends(require_heartbeat_token)]


def unknown_group_key() -> HTTPException:
    """The one answer to every key that is no group's."""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="No heartbeat group has this key"
    )


async def require_group_key(
    key: str,
    name: str,
    request: Request,
) -> str:
    """The key in the address a group's job calls, once it is a group's: the whole
    credential of the call. Judged and counted as a heartbeat's own token is
    (`require_heartbeat_token`), each name of a right one apart.
    """
    async with worker_session() as db:
        known = await HeartbeatGroupCoreService.is_key(db, key)
    wait = (
        count_group_ping(group_key_digest(key), name)
        if known
        else count_ping_guess(client_ip_from_request(request))
    )
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Called too often",
            headers={"Retry-After": str(wait)},
        )
    if not known:
        raise unknown_group_key()
    return key


# The key in the address a group's jobs call (path parameters key and name).
HeartbeatGroupKey = Annotated[str, Depends(require_group_key)]


def said_by_call(request: Request) -> dict[str, str]:
    """What a group's job says of the heartbeat its call may make, by the query's own
    names.

    Raises:
        HTTPException: It says something no call may.
    """
    asked = request.query_params
    refused = sorted(set(asked) - {"create", "rid", *SAID_BY_A_CALL})
    if refused:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"A call cannot say this of a heartbeat: {', '.join(refused)[:200]}. "
            f"It can say {', '.join(SAID_BY_A_CALL)}",
        )
    return {field: asked[field] for field in SAID_BY_A_CALL if field in asked}


# What a call says of the heartbeat it may make.
SaidByCall = Annotated[dict[str, str], Depends(said_by_call)]
