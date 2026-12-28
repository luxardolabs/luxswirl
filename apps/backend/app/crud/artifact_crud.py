"""
Artifact CRUD - database queries for what checks record (screenshots, logs, traces).

A failed run's are in `check_artifacts`, and those of each check's newest passing run
in `latest_pass_artifacts`; a read by id or by run looks in both.
"""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud._request_wait import within_request_wait
from app.models.check_artifact_model import CheckArtifact
from app.models.check_result_model import CheckResult
from app.models.latest_pass_artifact_model import LatestPassArtifact

# The first key of the two-key advisory lock that keeps the uploads of one check's
# passing runs to one transaction at a time (the second is the check id's hashtext).
_LATEST_PASS_LOCK_CLASS = 1_826_301_574


class ArtifactCRUD:
    """Database queries for check artifacts."""

    # ── Writes (flushed; the session owner commits) ───────────────────────────

    @staticmethod
    async def add_artifact[T: (CheckArtifact, LatestPassArtifact)](
        db: AsyncSession, artifact: T
    ) -> T:
        db.add(artifact)
        await db.flush()
        await db.refresh(artifact, ["created_at"])
        return artifact

    @staticmethod
    async def delete_failed_runs_older_than(db: AsyncSession, cutoff: datetime) -> int:
        """Delete what `check_artifacts` holds from before cutoff. Returns how many."""
        # RETURNING hands the ids back, so the count is typed and not the driver's
        # untyped `rowcount`; retention bounds how many there are.
        gone = await db.scalars(
            delete(CheckArtifact)
            .where(CheckArtifact.created_at < cutoff)
            .returning(CheckArtifact.id)
        )
        return len(gone.all())

    @staticmethod
    async def delete_older_than(db: AsyncSession, cutoff: datetime) -> int:
        """Delete artifacts created before cutoff. Returns how many were deleted.

        One an upload is replacing is left to it, so the two never wait for each
        other's rows."""
        # `check_artifacts` first, as a delete of a check empties the two: the other
        # way round, each would hold what the other waits for.
        deleted = await ArtifactCRUD.delete_failed_runs_older_than(db, cutoff)
        old = (
            select(LatestPassArtifact.id)
            .where(LatestPassArtifact.created_at < cutoff)
            .with_for_update(skip_locked=True)
        )
        latest = await db.scalars(
            delete(LatestPassArtifact)
            .where(LatestPassArtifact.id.in_(old))
            .returning(LatestPassArtifact.id)
        )
        return deleted + len(latest.all())

    # ── The newest passing run of each check ──────────────────────────────────

    @staticmethod
    async def hold_latest_pass(db: AsyncSession, check_id: UUID) -> bool:
        """Have this transaction alone decide which passing run of the check is the
        newest, to its end. Only uploads take it, a request waiting at most part of its
        statement timeout; False when that wait ran out."""

        async def take() -> bool:
            await db.execute(
                select(
                    func.pg_advisory_xact_lock(
                        _LATEST_PASS_LOCK_CLASS, func.hashtext(str(check_id))
                    )
                )
            )
            return True

        return await within_request_wait(db, take) is not None

    @staticmethod
    async def settle_runs(
        db: AsyncSession, check_id: UUID, since: datetime, until: datetime
    ) -> None:
        """Record whether each undecided run of the check passed, for those whose result
        is stored, looked for between `since` and `until`. One statement however many
        there are, its size the same for any number."""
        slack = timedelta(seconds=1)  # for a stamp the agent wrote in two forms
        ran_at = LatestPassArtifact.check_result_timestamp
        await db.execute(
            update(LatestPassArtifact)
            .where(
                LatestPassArtifact.check_id == check_id,
                LatestPassArtifact.run_passed.is_(None),
                CheckResult.check_id == check_id,
                CheckResult.id == LatestPassArtifact.check_result_id,
                CheckResult.timestamp.between(ran_at - slack, ran_at + slack),
                CheckResult.timestamp.between(since, until),
            )
            .values(run_passed=CheckResult.success)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def newest_pass(
        db: AsyncSession, check_id: UUID
    ) -> tuple[datetime, UUID] | None:
        """When the newest passing run stored here ran, and its result's id."""
        row = (
            await db.execute(
                select(
                    LatestPassArtifact.check_result_timestamp,
                    LatestPassArtifact.check_result_id,
                )
                .where(
                    LatestPassArtifact.check_id == check_id,
                    LatestPassArtifact.run_passed.is_(True),
                )
                .order_by(
                    LatestPassArtifact.check_result_timestamp.desc(),
                    LatestPassArtifact.check_result_id.desc(),
                )
                .limit(1)
            )
        ).one_or_none()
        return None if row is None else (row[0], row[1])

    @staticmethod
    async def hold_undecided_to(
        db: AsyncSession, check_id: UUID, agent_id: UUID, most: int
    ) -> None:
        """Delete this agent's oldest undecided artifacts of the check past `most`."""
        past = (
            select(LatestPassArtifact.id)
            .where(
                LatestPassArtifact.check_id == check_id,
                LatestPassArtifact.agent_id == agent_id,
                LatestPassArtifact.run_passed.is_(None),
            )
            .order_by(LatestPassArtifact.created_at.desc(), LatestPassArtifact.id)
            .offset(most)
        )
        await db.execute(
            delete(LatestPassArtifact)
            .where(LatestPassArtifact.id.in_(past))
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    async def delete_passes_but(db: AsyncSession, check_id: UUID, newest: UUID) -> None:
        """Delete what the check's passing runs recorded, except the run `newest`."""
        await db.execute(
            delete(LatestPassArtifact).where(
                LatestPassArtifact.check_id == check_id,
                LatestPassArtifact.run_passed.is_(True),
                LatestPassArtifact.check_result_id != newest,
            )
        )

    # ── Reads ─────────────────────────────────────────────────────────────────

    @staticmethod
    async def get_by_id(
        db: AsyncSession, artifact_id: UUID
    ) -> CheckArtifact | LatestPassArtifact | None:
        latest = await db.scalar(
            select(LatestPassArtifact).where(LatestPassArtifact.id == artifact_id)
        )
        if latest is not None:
            return latest
        result = await db.execute(
            select(CheckArtifact).where(CheckArtifact.id == artifact_id)
        )
        return result.scalar_one_or_none()
