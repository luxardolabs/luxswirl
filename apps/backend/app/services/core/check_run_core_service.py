"""
Check runs - a check run once, now, because someone asked.

A body can be tried before it is saved, and a saved check run without waiting for its
interval. The run waits in `check_runs` for its agent, which hears of it in the answer
to its next report or heartbeat, takes it, and answers its result there.

What a try finds is stored nowhere else and told to nobody. An enabled check's run is
that check's own, run early: the agent also retries and reports it as it does every
run, so its history and its alerts agree with what the person was shown. A disabled
check's is not, since nobody watches it.

A synthetic check is code, so to run one is an admin's, as to make one is
(`actor_is_admin`), judged as the run is asked for and again as the agent takes it.
A body that is not saved is copied into the run as it was judged. A saved check is read
again as the agent takes it, so what runs, and is stored, is the check as it then is:
one made synthetic meanwhile, or moved to another agent, is not run. A run is for its
one agent, so no placement is to judge.
"""

import asyncio
import contextlib
import time
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_features import can_judge, can_run_when_asked, needed_features
from app.core.check_config import TYPE_FIELDS, pack_config
from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    AuthorizationException,
    CheckNotFoundException,
    CheckRunLimitException,
    DatabaseException,
    NotFoundException,
    ValidationException,
)
from app.core.kept_answer import kept_answer
from app.core.latency_limits import require_limits
from app.core.liveness import handed_off, heartbeat_interval
from app.core.rate_limit import count_check_run
from app.core.synthetic_guard import SYNTHETIC, require_admin_actor, validate_script
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_run_crud import CheckRunCRUD
from app.crud.shared_script_crud import SharedScriptCRUD
from app.db import worker_session
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.check_run_model import CheckRun
from app.models.enum_model import (
    AgentApprovalStatus,
    AssignmentMode,
    CheckRunStatus,
    CheckType,
)
from app.schemas.check_judging_schema import Judging, judging_rules
from app.schemas.check_result_schema import CheckResultCreate
from app.schemas.check_run_schema import (
    CheckRunAnswer,
    CheckRunClaim,
    CheckRunOrder,
    CheckRunResponse,
    CheckRunResult,
)
from app.schemas.check_schema import AgentSecret, CheckCreate
from app.schemas.secret_use_schema import CheckUse
from app.services.core._agent_features import secrets_refusal
from app.services.core._check_endpoints import vetted_create
from app.services.core._check_script import scripted_config
from app.services.core._secret_use import (
    given_secrets,
    given_to_try,
    judge_new,
    require_scripts_may_run,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.user_core_service import UserCoreService
from app.shared.agent_protocol import (
    FEATURE_ACCEPTED_STATUSES,
    FEATURE_ASSERTIONS,
    FEATURE_LATENCY_LIMIT,
    FEATURE_REQUEST,
    FEATURE_SCRIPT_PARAMS,
    FEATURE_SECRETS,
    FEATURE_TCP_TLS,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.check_run")

# The most runs one agent may have yet to answer.
MAX_OPEN_RUNS = 20
# The most of them one user may have asked for, so none takes them all.
MAX_OPEN_FOR_USER = 5
# The most requests of one user, and of one agent, held open for a run at once in this
# process, each a small read a second. One past it is answered at once.
WAITS_FOR_USER = 4
WAITS_FOR_AGENT = 2
# Past the agent's heartbeat interval, and past the check's own timeout: how much
# longer a run is waited for before it is given up.
MARGIN = timedelta(seconds=60)
# How many runs an agent has in hand at once (`PLACES`, apps/agent), and the longest one
# waits for those before it, however many they are.
AGENT_PLACES = 2
LONGEST_WAIT = timedelta(minutes=30)
# How long a run is kept once it ended.
KEPT_FOR = timedelta(hours=1)
# How often a waiting request looks again.
LOOK_AGAIN_SECONDS = 1.0
# The agent's timeout for a check stored with none.
DEFAULT_TIMEOUT_SECONDS = 5

# What an agent that lacks a feature cannot do, and what to do about it. One that has a
# later feature has the earlier ones, but for the secrets, which its address decides.
_LACKS = {
    FEATURE_SECRETS: "takes no secrets",
    FEATURE_SCRIPT_PARAMS: "cannot hand a script its target or parameters: update it",
    FEATURE_LATENCY_LIMIT: (
        "cannot fail a check by its latency: update it, or leave latency_fail_ms out"
    ),
    FEATURE_REQUEST: "cannot send headers or a body, nor connect elsewhere: update it",
    FEATURE_TCP_TLS: "cannot do TLS on a TCP check: update it",
    FEATURE_ASSERTIONS: "cannot judge assertions: update it",
    FEATURE_ACCEPTED_STATUSES: (
        "cannot judge several accepted statuses: update it, or use one expected status"
    ),
}

NOT_TAKEN = (
    "The agent did not take the run in time: it was busy with other runs, or lost the "
    "server"
)
NOT_ANSWERED = "The agent took the run and sent no result in time: it may have stopped"
NOT_ALLOWED = "Not run: who asked for it may no longer run this check"
CHANGED = (
    "Not run: the check was changed, moved or deleted before its agent took the run. "
    "Run it again"
)
LOST = "Not run: what was to be tried could not be read. Try it again"
UNREADABLE = "The agent's answer could not be read"


def _agents_form(run_id: UUID, source: CheckCreate | Check) -> dict[str, Any]:
    """`source` as the agent's check list holds a check, under `run_id` when it is
    not saved, and then with the settings a save would store. It is always enabled: it
    runs because someone asked."""
    form: dict[str, Any] = {
        "id": str(source.id if isinstance(source, Check) else run_id),
        "display_name": source.display_name,
        "check_type": source.check_type,
        "target": source.target,
        "enabled": True,
        "interval_seconds": source.interval_seconds,
        "timeout_seconds": source.timeout_seconds,
        "retry_attempts": source.retry_attempts,
        "retry_interval_seconds": source.retry_interval_seconds,
        "latency_fail_ms": source.latency_fail_ms,
    }
    if isinstance(source, Check):
        settings = {
            f: getattr(source, f) for f in TYPE_FIELDS.get(form["check_type"], ())
        }
    else:
        settings = pack_config(source, source.check_type)
    form |= settings
    if source.check_type == SYNTHETIC:
        form["script_code"] = source.script_code
    return form


# In a body that waits for its agent: whether who asked acted as an admin. Taken out
# before the body is handed over.
_AS_ADMIN = "asked_as_admin"


def _with_secrets(form: dict[str, Any], given: list[AgentSecret]) -> dict[str, Any]:
    """A check in its agent's form with the secrets it refers to, put in as it is handed
    over: what waits in the database holds a reference alone."""
    return form | {"secrets": [secret.model_dump() for secret in given]}


_waits: Counter[UUID] = Counter()


@contextlib.contextmanager
def _waiting(who: UUID, seconds: float, most: int) -> Iterator[float]:
    """How long a request of `who` may be held open: `seconds`, or not at all when
    `most` of theirs are."""
    if _waits[who] >= most:
        yield 0.0
        return
    _waits[who] += 1
    try:
        yield seconds
    finally:
        _waits[who] -= 1
        if _waits[who] <= 0:
            del _waits[who]


async def _pause(seconds: float, gone: asyncio.Event) -> None:
    """Wait `seconds`, or until the caller is `gone`."""
    try:
        await asyncio.wait_for(gone.wait(), seconds)
    except TimeoutError:
        return


def _name(agent: Agent) -> str:
    return agent.agent_name or agent.hostname or str(agent.id)


class CheckRunCoreService:
    """Asks an agent to run a check once, hands the run over, and keeps its answer."""

    # ── Asking ────────────────────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("agent_id",))
    async def ask_to_test(
        db: AsyncSession,
        agent_id: UUID,
        data: CheckCreate,
        *,
        asker_id: UUID,
        actor_is_admin: bool,
        token_id: UUID | None,
    ) -> CheckRunResponse:
        """Ask the agent to run a check that is not saved. It is judged as a create
        judges it, but for what only a saved check has: a name of its own, a parent,
        a selector (it runs on the agent named, alone).

        Raises:
            AuthorizationException: It is synthetic, and the caller no admin.
            CheckTargetBlockedError: An address is refused, as at a save.
            SyntheticSecurityError: Its script is refused, as at a save.
            ValidationException: Its settings are refused, or the agent cannot
                run it now (the message says why).
            CheckRunLimitException: Too many runs asked for.
        """
        CheckRunCoreService._require_may_run(
            data.check_type, asker_id, actor_is_admin=actor_is_admin
        )
        CheckRunCoreService._count(asker_id)
        data = await vetted_create(db, data)
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        require_limits(data.latency_warn_ms, data.latency_fail_ms)
        _, config = await scripted_config(
            db, data.check_type, pack_config(data, data.check_type), data.script_code
        )
        needed = needed_features(data.check_type, config, data.latency_fail_ms)
        await CheckRunCoreService._require_ready(db, agent, needed, asker_id)
        await judge_new(
            db,
            data,
            config,
            Judging(
                judging_rules(config, data.latency_fail_ms),
                needed,
                agent,
                AssignmentMode.MANUAL,
                None,
            ),
            actor_is_admin=actor_is_admin,
        )
        if data.check_type == SYNTHETIC:
            await require_scripts_may_run(db, agent)
        if data.check_type == SYNTHETIC and data.script_code:
            validate_script(
                data.script_code,
                action="TEST",
                check_name=data.display_name,
                agent_id=agent_id,
            )
        return await CheckRunCoreService._ask(
            db,
            agent,
            data,
            asker_id=asker_id,
            token_id=token_id,
            stored=False,
            actor_is_admin=actor_is_admin,
        )

    @staticmethod
    @spanned(ids=("agent_id", "check_id"))
    async def ask_to_run(
        db: AsyncSession,
        check_id: UUID,
        *,
        agent_id: UUID | None,
        asker_id: UUID,
        actor_is_admin: bool,
        token_id: UUID | None,
    ) -> CheckRunResponse:
        """Ask an agent of a saved check, enabled or not, to run it now. An enabled
        one's result is stored too, as its scheduled runs' are.

        Raises:
            CheckNotFoundException: No such check, or a heartbeat, which no agent
                runs.
            CheckBusyException: Another write is deleting it.
            AuthorizationException: It is synthetic, and the caller no admin.
            ValidationException: Several agents run it and none is named, or the
                agent does not run it, or cannot now.
            CheckRunLimitException: Too many runs asked for.
        """
        # Held before the agent the insert references, the order a delete of its
        # agent takes them in.
        await CheckCRUD.hold_existing(db, [check_id])
        check = await CheckCoreService.get_check_by_id(
            db, check_id, include_script_code=True
        )
        if check.check_type == CheckType.HEARTBEAT:
            raise CheckNotFoundException("checks", str(check_id))
        CheckRunCoreService._require_may_run(
            check.check_type, asker_id, actor_is_admin=actor_is_admin
        )
        CheckRunCoreService._count(asker_id)
        agent = await CheckRunCoreService._runner(db, check, agent_id)
        await CheckRunCoreService._require_ready(
            db, agent, check.needed_features, asker_id
        )
        if check.check_type == SYNTHETIC:
            await require_scripts_may_run(db, agent)
        return await CheckRunCoreService._ask(
            db,
            agent,
            check,
            asker_id=asker_id,
            token_id=token_id,
            stored=check.enabled,
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def agents_to_choose(db: AsyncSession, check_id: UUID) -> dict[UUID, str]:
        """The agents that run a saved check, by name, when one is to be named to run
        it now; none when only one does, or there is no such check."""
        check = await CheckCRUD.get_as_stored(db, check_id)
        if check is None:
            return {}
        runners = set(await AgentAssignmentCoreService.agents_running(db, check))
        if len(runners) < 2:
            return {}
        agents = await AgentCRUD.list_active_unloaded(db)
        names = {agent.id: _name(agent) for agent in agents if agent.id in runners}
        return dict(sorted(names.items(), key=lambda named: named[1].lower()))

    @staticmethod
    def _require_may_run(
        check_type: str, asker_id: UUID, *, actor_is_admin: bool
    ) -> None:
        if check_type != SYNTHETIC:
            return
        require_admin_actor(actor_is_admin=actor_is_admin)
        logger.warning(
            "SECURITY AUDIT: Synthetic check run asked for",
            extra={"event": "synthetic_check_run", "user_id": str(asker_id)},
        )

    @staticmethod
    def _count(asker_id: UUID) -> None:
        wait = count_check_run(asker_id)
        if wait is not None:
            raise CheckRunLimitException(
                f"Too many runs asked for: try again in {wait} s", retry_after=wait
            )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def _runner(db: AsyncSession, check: Check, agent_id: UUID | None) -> Agent:
        """The agent to run a saved check on: the one named, which must be one that
        runs it, or the only one that does."""
        runners = await AgentAssignmentCoreService.agents_running(db, check)
        if agent_id is None:
            if len(runners) > 1:
                raise ValidationException(
                    f"{len(runners)} agents run this check: name one as agent_id"
                )
            if not runners:
                raise ValidationException("No active agent runs this check")
            agent_id = runners[0]
        elif agent_id not in runners:
            raise ValidationException("That agent does not run this check")
        return await AgentCoreService.get_agent_by_id(db, agent_id)

    @staticmethod
    @spanned()
    async def _require_ready(
        db: AsyncSession,
        agent: Agent,
        needed: frozenset[str],
        asker_id: UUID,
    ) -> None:
        """Refuse at once a run the agent would not take, or could not judge, and one
        past what it, or the user, may have open: counted one ask at a time."""
        name, now = _name(agent), utc_now()
        if agent.approval_status != AgentApprovalStatus.ACTIVE:
            raise ValidationException(
                f"Agent {name} is {agent.approval_status}: it runs nothing"
            )
        if handed_off(agent, now):
            raise ValidationException(f"Agent {name} is offline: it can run nothing")
        if not can_run_when_asked(agent.features):
            raise ValidationException(
                f"Agent {name} is of a release that cannot run a check when asked: "
                "update it"
            )
        if not can_judge(agent.features, needed):
            missing = needed - set(agent.features or ())
            why = next(text for each, text in _LACKS.items() if each in missing)
            if FEATURE_SECRETS in missing:
                why = f"{why}. {secrets_refusal([agent])}"
            raise ValidationException(f"Agent {name} {why}")
        await CheckRunCRUD.hold_asks(db, agent.id)
        every, own = await CheckRunCRUD.count_open(db, agent.id, asker_id, now)
        if own >= MAX_OPEN_FOR_USER:
            raise CheckRunLimitException(
                f"You have {own} runs waiting on agent {name}: wait for one",
                retry_after=10,
            )
        if every >= MAX_OPEN_RUNS:
            raise CheckRunLimitException(
                f"Agent {name} has {every} runs to answer: wait for one",
                retry_after=10,
            )

    @staticmethod
    @spanned()
    async def _ask(
        db: AsyncSession,
        agent: Agent,
        source: CheckCreate | Check,
        *,
        asker_id: UUID,
        token_id: UUID | None,
        stored: bool,
        actor_is_admin: bool = False,
    ) -> CheckRunResponse:
        now, run_id = utc_now(), uuid4()
        expires_at = await CheckRunCoreService._given_up_at(db, agent, asker_id, now)
        run = await CheckRunCRUD.add(
            db,
            CheckRun(
                id=run_id,
                agent_id=agent.id,
                check_id=source.id if isinstance(source, Check) else None,
                requested_by=asker_id,
                token_id=token_id,
                is_synthetic=source.check_type == SYNTHETIC,
                stored=stored,
                status=CheckRunStatus.WAITING,
                timeout_seconds=source.timeout_seconds or DEFAULT_TIMEOUT_SECONDS,
                # A saved check is read again as its agent takes the run.
                body=(
                    None
                    if isinstance(source, Check)
                    else {**_agents_form(run_id, source), _AS_ADMIN: actor_is_admin}
                ),
                will_retry=False,
                requested_at=now,
                expires_at=expires_at,
            ),
        )
        logger.info(
            "Asked an agent to run a check",
            extra={
                "run_id": str(run_id),
                "agent_id": str(agent.id),
                "check_id": str(run.check_id) if run.check_id else None,
                "check_type": source.check_type,
                "user_id": str(asker_id),
            },
        )
        return CheckRunCoreService._response(run, now)

    @staticmethod
    @spanned()
    async def _given_up_at(
        db: AsyncSession, agent: Agent, asker_id: UUID, now: datetime
    ) -> datetime:
        """When a run asked for now is given up unless its agent takes it: time for the
        agent to ask, and for what goes first to end. That is the user's own open
        runs, one at a time, or every place's share of all there are. Each counts for
        the longest it may run, never for when it is itself given up: that has the
        waiting of those before it in it, and would grow with every ask."""
        own = every = held = timedelta()
        for run in await CheckRunCRUD.list_open(db, agent.id, now):
            if run.status == CheckRunStatus.RUNNING:
                longest = run.expires_at - now
                held = max(held, longest)
            else:
                longest = timedelta(seconds=run.timeout_seconds) + MARGIN
                every += longest
            if run.requested_by == asker_id:
                own += longest
        asks = timedelta(seconds=heartbeat_interval(agent))
        ahead = max(asks, own, held + every / AGENT_PLACES)
        return now + min(ahead, LONGEST_WAIT) + MARGIN

    # ── Reading ───────────────────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("run_id",))
    async def read(
        db: AsyncSession, run_id: UUID, *, reader_id: UUID, reads_any: bool
    ) -> CheckRunResponse:
        """A run, for who asked for it or (`reads_any`) an admin. A viewer reads none: the routes
        are an editor's, who reads results whole.

        Raises:
            NotFoundException: No such run, or another user's.
        """
        run = await CheckRunCRUD.get(db, run_id)
        if run is None or not (reads_any or run.requested_by == reader_id):
            raise NotFoundException(f"No check run {run_id}")
        return CheckRunCoreService._response(run, utc_now())

    @staticmethod
    @spanned(ids=("run_id",))
    async def wait_for(
        run_id: UUID,
        seconds: float,
        *,
        reader_id: UUID,
        reads_any: bool,
        token_id: UUID,
    ) -> CheckRunResponse:
        """The run once it has ended, or as it is after `seconds`. Each look is a
        session of its own, so a caller that waits holds no database connection, and
        judges the reader again: a role or a token taken away while they waited reads
        nothing.

        Raises:
            NotFoundException: As `read`.
            AuthorizationException: The reader is no editor now, or the token they
                ask with has ended.
        """
        with _waiting(reader_id, seconds, WAITS_FOR_USER) as allowed:
            until = time.monotonic() + allowed
            while True:
                async with worker_session() as db:
                    run = await CheckRunCoreService.read(
                        db, run_id, reader_id=reader_id, reads_any=reads_any
                    )
                    await CheckRunCoreService._require_still_reads(
                        db, reader_id, token_id, reads_any=reads_any
                    )
                left = until - time.monotonic()
                if run.finished_at is not None or left <= 0:
                    return run
                await asyncio.sleep(min(LOOK_AGAIN_SECONDS, left))

    @staticmethod
    @spanned()
    async def _require_still_reads(
        db: AsyncSession, reader_id: UUID, token_id: UUID, *, reads_any: bool
    ) -> None:
        holds_role = (
            UserCoreService.is_active_admin
            if reads_any
            else UserCoreService.is_active_editor
        )
        if not (
            await holds_role(db, reader_id)
            and await ApiTokenCoreService.is_live(db, token_id, reader_id)
        ):
            raise AuthorizationException("You may no longer read this check run")

    @staticmethod
    def _response(run: CheckRun, now: datetime) -> CheckRunResponse:
        """The run as it is by `now`: one past its time is a failed one, whether or
        not the cleanup has been by."""
        status, error, finished_at = run.status, run.error, run.finished_at
        message: str | None = None
        if finished_at is None and run.expires_at <= now:
            error = NOT_TAKEN if status == CheckRunStatus.WAITING else NOT_ANSWERED
            status, finished_at = CheckRunStatus.FAILED, run.expires_at
        elif status == CheckRunStatus.WAITING:
            left = int((run.expires_at - now).total_seconds())
            message = (
                "The agent takes it as it next reports or sends its heartbeat, once "
                f"your earlier runs there have ended; it is given up in {left} s"
            )
        elif status == CheckRunStatus.RUNNING:
            message = "The agent is running it"
        return CheckRunResponse(
            id=run.id,
            agent_id=run.agent_id,
            check_id=run.check_id,
            status=status,
            requested_at=run.requested_at,
            started_at=run.started_at,
            finished_at=finished_at,
            result=None if run.result is None else CheckRunResult(**run.result),
            error=error,
            stored=run.stored,
            will_retry=run.will_retry,
            message=message,
        )

    # ── The agent's side ──────────────────────────────────────────────────────

    @staticmethod
    @spanned(ids=("agent_id",))
    async def claim(
        agent_id: UUID,
        verified_key_hash: str | None,
        *,
        limit: int,
        wait: float,
        gone: asyncio.Event,
    ) -> CheckRunClaim:
        """The runs that wait for the agent, at most `limit`, handed over; when none
        does, the first that comes within `wait` seconds. No database connection is
        held while it waits. Nothing is handed over once the agent is `gone`: a run is
        handed over once, and one sent to a closed connection would be lost.

        Raises:
            AuthenticationException: The agent's key changed meanwhile.
            AuthorizationException: The agent left active meanwhile.
        """
        with _waiting(agent_id, wait, WAITS_FOR_AGENT) as allowed:
            until = time.monotonic() + allowed
            while not gone.is_set():
                async with worker_session() as db:
                    if await CheckRunCRUD.any_waiting(db, agent_id):
                        taken = await CheckRunCoreService.take(
                            db, agent_id, verified_key_hash, limit
                        )
                        if taken.runs:
                            return taken
                left = until - time.monotonic()
                if left <= 0:
                    break
                await _pause(min(LOOK_AGAIN_SECONDS, left), gone)
        return CheckRunClaim()

    @staticmethod
    @spanned(ids=("agent_id",))
    async def take(
        db: AsyncSession, agent_id: UUID, verified_key_hash: str | None, limit: int
    ) -> CheckRunClaim:
        """Hand the agent its oldest waiting runs. Each is judged again: who asked
        must still hold the role it needed, and a saved check must still be this
        agent's to run (`_saved_form`), its result stored only while it is enabled. A
        body handed over is kept no longer."""
        # The agent's row first, as every write that holds it out takes it.
        await AgentCoreService.require_still_admitted(db, agent_id, verified_key_hash)
        now = utc_now()
        orders: list[CheckRunOrder] = []
        for run in await CheckRunCRUD.lock_waiting(db, agent_id, now, limit):
            body: dict[str, Any] | None = None
            refusal = NOT_ALLOWED
            if await CheckRunCoreService._still_allowed(db, run):
                refusal = LOST if run.check_id is None else CHANGED
                # One that does not decrypt is this run's failure alone.
                try:
                    body = (
                        await CheckRunCoreService._tried_form(db, run)
                        if run.check_id is None
                        else await CheckRunCoreService._saved_form(
                            db, run, run.check_id
                        )
                    )
                except ValidationException as e:
                    record_exception_in_span(e)
                    refusal = f"Not run: {e.message}"
                except DatabaseException as e:
                    record_exception_in_span(e)
                    logger.warning(
                        "A check run could not be read",
                        extra={"run_id": str(run.id), "error_type": type(e).__name__},
                    )
            run.body = None
            if body is None:
                run.status, run.finished_at = CheckRunStatus.FAILED, now
                run.error, run.stored = refusal, False
                continue
            run.status, run.started_at = CheckRunStatus.RUNNING, now
            run.expires_at = now + timedelta(seconds=run.timeout_seconds) + MARGIN
            run.keeps_answer = body.get("keep_failed_answer") is True
            orders.append(CheckRunOrder(run_id=run.id, check=body, report=run.stored))
        await CheckRunCRUD.save(db)
        protection = await SettingsCoreService.get_network_protection(db)
        return CheckRunClaim(
            runs=orders, block_private_networks=protection.block_private_networks
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def _saved_form(
        db: AsyncSession, run: CheckRun, check_id: UUID
    ) -> dict[str, Any] | None:
        """The saved check as it is now, for the agent to run, and in `run.stored`
        whether its result is the check's own; None when this agent no longer runs it
        or cannot judge it, or it became synthetic, which who asked was not judged
        for.

        Raises:
            ValidationException: The agent may not be handed it any more.
        """
        check = await CheckCRUD.get_as_stored(db, check_id, include_script_code=True)
        if check is None or (check.check_type == SYNTHETIC) != run.is_synthetic:
            return None
        if run.agent_id not in await AgentAssignmentCoreService.agents_running(
            db, check
        ):
            return None
        agent = await AgentCoreService.get_agent_by_id(db, run.agent_id)
        if not can_judge(agent.features, check.needed_features):
            return None
        if run.is_synthetic:
            await require_scripts_may_run(db, agent)
        run.stored = check.enabled
        run.timeout_seconds = check.timeout_seconds or DEFAULT_TIMEOUT_SECONDS
        given = await given_secrets(db, agent, [check])
        form = await CheckRunCoreService._with_script(db, _agents_form(run.id, check))
        return form and _with_secrets(form, given.get(check.id, []))

    @staticmethod
    @spanned()
    async def _with_script(
        db: AsyncSession, form: dict[str, Any]
    ) -> dict[str, Any] | None:
        """A check in its agent's form with the code of the shared script it names, as
        that is now; None when there is no such script any more."""
        if not form.get("script_ref"):
            return form
        code = await SharedScriptCRUD.code_of(db, str(form["script_ref"]))
        return None if code is None else form | {"script_code": code}

    @staticmethod
    @spanned()
    async def _tried_form(db: AsyncSession, run: CheckRun) -> dict[str, Any] | None:
        """The body that was asked for, for the agent to run, with the secrets it refers
        to as they may be given now; None when there is no such body.

        Raises:
            ValidationException: The agent may not be handed it any more.
        """
        body = await CheckRunCRUD.body_of(db, run.id)
        if body is None:
            return None
        as_admin = body.pop(_AS_ADMIN, False) is True
        agent = await AgentCoreService.get_agent_by_id(db, run.agent_id)
        if run.is_synthetic:
            await require_scripts_may_run(db, agent)
        try:
            check_type = CheckType(body["check_type"])
            use = CheckUse(
                check_type,
                str(body["target"]),
                {
                    field: body[field]
                    for field in TYPE_FIELDS.get(check_type, ())
                    if body.get(field) is not None
                },
                body.get("script_code"),
            )
            refers = bool(use.uses())
        # swallowed-exceptions: a body nobody can read is this run's failure (LOST), which its caller says
        except (KeyError, ValueError) as exc:
            record_exception_in_span(exc)
            return None
        if refers and not can_judge(agent.features, frozenset({FEATURE_SECRETS})):
            raise ValidationException(f"Agent {_name(agent)} takes no secrets now")
        if as_admin:
            as_admin = await UserCoreService.is_active_admin(db, run.requested_by)
        given = await given_to_try(db, agent, run.id, use, by_admin=as_admin)
        form = await CheckRunCoreService._with_script(db, body)
        return form and _with_secrets(form, given)

    @staticmethod
    @spanned()
    async def _still_allowed(db: AsyncSession, run: CheckRun) -> bool:
        """Whether who asked could ask again: their role, and the token they used."""
        if run.token_id is not None and not await ApiTokenCoreService.is_live(
            db, run.token_id, run.requested_by
        ):
            return False
        if run.is_synthetic:
            return await UserCoreService.is_active_admin(db, run.requested_by)
        return await UserCoreService.is_active_editor(db, run.requested_by)

    @staticmethod
    @spanned(ids=("run_id",))
    async def agent_of(db: AsyncSession, run_id: UUID) -> UUID | None:
        """The agent a run was handed to; None when there is no such run."""
        run = await CheckRunCRUD.get(db, run_id)
        return run.agent_id if run else None

    @staticmethod
    @spanned(ids=("agent_id", "run_id"))
    async def answer(
        db: AsyncSession,
        run_id: UUID,
        agent_id: UUID,
        data: CheckRunAnswer,
        *,
        verified_key_hash: str | None,
    ) -> bool:
        """Keep what the agent answers for a run; whether the run still waited for
        it. Read as a report's result is, one that cannot be is the run's failure.

        Raises:
            AuthenticationException: The agent's key changed meanwhile.
            AuthorizationException: The agent left active meanwhile.
        """
        await AgentCoreService.require_still_admitted(db, agent_id, verified_key_hash)
        result: dict[str, Any] | None = None
        try:
            read = CheckResultCreate.model_validate(data.result)
        except ValidationError as exc:
            record_exception_in_span(exc)
            logger.warning(
                "Invalid answer for a check run",
                extra={"run_id": str(run_id), "error_count": exc.error_count()},
            )
        else:
            response = (read.metrics or {}).get("response")
            certificate = (
                response.get("ssl_certificate") if isinstance(response, dict) else None
            )
            if isinstance(response, dict) and isinstance(certificate, dict):
                response["ssl_certificate"] = (
                    CheckResultCoreService.compute_ssl_cert_info(
                        certificate,
                        await CheckResultCoreService.certificate_warning_days(db),
                    )
                )
            result = read.model_dump(
                mode="json", include=set(CheckRunResult.model_fields)
            )
            run = await CheckRunCRUD.get(db, run_id)
            result["response_data"] = kept_answer(
                read.success,
                read.response_data,
                keeps=run is not None and run.keeps_answer,
            )
        taken = await CheckRunCRUD.finish(
            db,
            run_id,
            utc_now(),
            result=result,
            error=UNREADABLE if result is None else None,
            will_retry=data.will_retry and result is not None,
        )
        await AgentKeyCoreService.note_key_used(db, agent_id)
        return taken


async def cleanup_check_runs() -> dict[str, int]:
    """Scheduler job: clear what a run no agent took still holds, and delete the runs
    that ended over `KEPT_FOR` ago."""
    now = utc_now()
    async with worker_session() as db:
        await CheckRunCRUD.clear_expired(db, now)
    async with worker_session() as db:
        deleted = await CheckRunCRUD.delete_ended(db, now - KEPT_FOR)
    return {"deleted": deleted}
