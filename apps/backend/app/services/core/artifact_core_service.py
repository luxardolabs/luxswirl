"""
Artifact service - business logic for check artifact operations.

What a check recorded is kept for every failed run, and for its newest passing run
alone: a check passes nearly always, and its recordings are megabytes a run. The server
holds to that whatever an agent sends, since an agent of any release sends every run's.
"""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock_lead import RESULT_CLOCK_TOLERANCE
from app.core.datetime_utils import utc_now
from app.core.exceptions import AuthorizationException, CheckNotFoundException
from app.core.telemetry import spanned
from app.crud.artifact_crud import ArtifactCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.models.check_artifact_model import CheckArtifact
from app.models.latest_pass_artifact_model import LatestPassArtifact
from app.schemas.check_artifact_schema import (
    CheckArtifactContent,
    CheckArtifactCreate,
    CheckArtifactResponse,
)
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_core_service import CheckCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.artifact")

# What the pages say in place of a screenshot or trace that is not there.
NO_LONGER_KEPT = (
    "This screenshot or trace is no longer kept. Every failed run keeps its own for as "
    "long as the Artifacts Retention setting says, and of the runs that passed only "
    "each check's newest does."
)
# How far back a run whose result was not stored with it is still looked up. An agent
# sends the results it holds within minutes of reaching the server.
_UNDECIDED_FOR = timedelta(days=7)
# The most artifacts one agent has waiting undecided for one check; past it, its own oldest
# go. At two a run, 500 runs: 41 hours of a check every five minutes whose results do not
# come. An agent that never sends a result fills no more than this, and only its own.
MAX_UNDECIDED = 1000


class ArtifactCoreService:
    """Service for check artifact operations."""

    @staticmethod
    @spanned(ids=("agent_id",))
    async def create_artifact(
        db: AsyncSession,
        agent_id: UUID,
        data: CheckArtifactCreate,
        *,
        verified_key_hash: str | None,
    ) -> CheckArtifactResponse:
        """Take an artifact one of `agent_id`'s check executions produced, and keep it
        when its run is one whose artifacts are kept (`_keep`). One that is not is
        answered as one a newer run has replaced since: with an id nothing has.

        The check must be one the agent may report
        (`AgentAssignmentCoreService.get_reportable_checks`): its manual check,
        a replicate check its selector matches, or a distribute check whose
        pool it is in.

        Args:
            db: Database session
            agent_id: The authenticated uploading agent
            data: Artifact creation data (includes base64-encoded binary data)
            verified_key_hash: The key hash the upload's key was checked
                against: the agent is judged again
                (`AgentCoreService.require_still_admitted`) before anything is
                written, and after the check's row is locked, as an agent delete
                locks them.

        Returns:
            The artifact's metadata

        Raises:
            CheckNotFoundException: If the artifact's check does not exist
            AuthorizationException: If the check is not assigned to the agent,
                or the agent left active meanwhile
            AuthenticationException: If the agent's key changed meanwhile
            CheckBusyException: If another write is deleting the check
            AgentBusyException: If another write holds the agent
        """
        await ArtifactCoreService._require_check(db, data.check_id)
        if not await AgentAssignmentCoreService.may_report_for_check(
            db, agent_id, data.check_id
        ):
            logger.warning(
                "Refused artifact for a check not assigned to the uploading agent",
                extra={"agent_id": str(agent_id), "check_id": str(data.check_id)},
            )
            raise AuthorizationException(
                "This check is not assigned to the uploading agent"
            )
        response = await ArtifactCoreService._keep(
            db, agent_id, data, verified_key_hash
        )
        await AgentKeyCoreService.note_key_used(db, agent_id)
        return response

    @staticmethod
    @spanned(ids=("agent_id",))
    async def _keep(
        db: AsyncSession,
        agent_id: UUID,
        data: CheckArtifactCreate,
        verified_key_hash: str | None,
    ) -> CheckArtifactResponse:
        """Store the artifact of a failed run, or of the check's newest passing one,
        whose older passing runs then lose theirs. Newest is by the results' own
        timestamps, over every agent that runs the check, so a run told of late takes
        no newer one's place.

        A run whose result is not stored yet (the agent holds it to send again) is kept
        undecided until it is, and settled as the check's next artifact comes, so a
        failed one is not lost to this: `MAX_UNDECIDED` for `agent_id`, who sent it, is
        the one bound. One stamped too far ahead for its result to be stored is not
        kept, since nobody could open it."""
        run, ran_at = data.check_result_id, data.check_result_timestamp
        passed = await CheckResultCRUD.passed(db, data.check_id, run, ran_at)
        latest_stamp = utc_now() + RESULT_CLOCK_TOLERANCE
        if passed is None and ran_at > latest_stamp:
            await AgentCoreService.require_still_admitted(
                db, agent_id, verified_key_hash
            )
            return ArtifactCoreService._not_kept(data)

        # Without it (another upload holds it past a request's wait) nothing stored is
        # touched, which would wait for that upload again: two runs may stay, until the
        # check's next upload.
        alone = await ArtifactCRUD.hold_latest_pass(db, data.check_id)
        # The check's row before any artifact's, the order a delete of it takes them.
        if not await CheckCRUD.hold_existing(db, [data.check_id]):
            raise CheckNotFoundException("unknown", str(data.check_id))
        await AgentCoreService.require_still_admitted(db, agent_id, verified_key_hash)

        if alone:
            await ArtifactCRUD.settle_runs(
                db, data.check_id, latest_stamp - _UNDECIDED_FOR, latest_stamp
            )
        newest = await ArtifactCRUD.newest_pass(db, data.check_id)
        if passed and (newest is None or newest < (ran_at, run)):
            newest = (ran_at, run)
        if alone and newest is not None:
            await ArtifactCRUD.delete_passes_but(db, data.check_id, newest[1])
        if passed and newest is not None and newest[1] != run:
            return ArtifactCoreService._not_kept(data)
        artifact: CheckArtifact | LatestPassArtifact
        if passed is False:
            artifact = await ArtifactCRUD.add_artifact(
                db, ArtifactCoreService._artifact(CheckArtifact, data)
            )
        else:
            latest = ArtifactCoreService._artifact(LatestPassArtifact, data)
            latest.agent_id = agent_id
            latest.run_passed = passed
            artifact = await ArtifactCRUD.add_artifact(db, latest)
            if alone and passed is None:
                await ArtifactCRUD.hold_undecided_to(
                    db, data.check_id, agent_id, MAX_UNDECIDED
                )
        return ArtifactCoreService._stored(artifact, agent_id)

    @staticmethod
    def _artifact[T: (CheckArtifact, LatestPassArtifact)](
        model: type[T], data: CheckArtifactCreate
    ) -> T:
        binary_data = data.get_binary_data()
        return model(
            check_id=data.check_id,
            check_result_id=data.check_result_id,
            check_result_timestamp=data.check_result_timestamp,
            artifact_type=data.artifact_type,
            content_type=data.content_type,
            filename=data.filename,
            size_bytes=len(binary_data),
            data=binary_data,
        )

    @staticmethod
    def _stored(
        artifact: CheckArtifact | LatestPassArtifact, agent_id: UUID
    ) -> CheckArtifactResponse:
        logger.info(
            "Created artifact",
            extra={
                "artifact_id": str(artifact.id),
                "artifact_type": artifact.artifact_type,
                "size_bytes": artifact.size_bytes,
                "check_id": str(artifact.check_id),
                "agent_id": str(agent_id),
            },
        )
        return ArtifactCoreService._metadata(artifact)

    @staticmethod
    def _not_kept(data: CheckArtifactCreate) -> CheckArtifactResponse:
        logger.debug(
            "Artifact not kept",
            extra={
                "check_id": str(data.check_id),
                "check_result_id": str(data.check_result_id),
            },
        )
        return CheckArtifactResponse(
            id=uuid4(),
            check_id=data.check_id,
            check_result_id=data.check_result_id,
            check_result_timestamp=data.check_result_timestamp,
            artifact_type=data.artifact_type,
            content_type=data.content_type,
            filename=data.filename,
            size_bytes=len(data.get_binary_data()),
            created_at=utc_now(),
        )

    @staticmethod
    def _metadata(
        artifact: CheckArtifact | LatestPassArtifact,
    ) -> CheckArtifactResponse:
        """The artifact's metadata in its API shape (never its bytes)."""
        return CheckArtifactResponse(
            id=artifact.id,
            check_id=artifact.check_id,
            check_result_id=artifact.check_result_id,
            check_result_timestamp=artifact.check_result_timestamp,
            artifact_type=artifact.artifact_type,
            content_type=artifact.content_type,
            filename=artifact.filename,
            size_bytes=artifact.size_bytes,
            created_at=artifact.created_at,
        )

    @staticmethod
    @spanned()
    async def get_artifact(
        db: AsyncSession, artifact_id: UUID
    ) -> CheckArtifactResponse | None:
        """An artifact's metadata, or None if there is no such artifact."""
        artifact = await ArtifactCRUD.get_by_id(db, artifact_id)
        return None if artifact is None else ArtifactCoreService._metadata(artifact)

    @staticmethod
    @spanned()
    async def get_artifact_content(
        db: AsyncSession, artifact_id: UUID
    ) -> CheckArtifactContent | None:
        """An artifact with its bytes, or None if there is no such artifact."""
        artifact = await ArtifactCRUD.get_by_id(db, artifact_id)
        if artifact is None:
            return None
        return CheckArtifactContent(
            **dict(ArtifactCoreService._metadata(artifact)), data=artifact.data
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def _require_check(db: AsyncSession, check_id: UUID) -> None:
        if await CheckCoreService.get_check_by_id(db, check_id) is None:
            raise CheckNotFoundException("unknown", str(check_id))
