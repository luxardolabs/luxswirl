"""
Artifact CRUD - database queries for what checks record (screenshots, logs, traces).

A failed run's are in `check_artifacts`, and those of each check's newest passing run
in `latest_pass_artifacts`; a read by id or by run looks in both.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud._request_wait import within_request_wait
from app.models.check_artifact_model import CheckArtifact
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
    async def list_latest_runs(
        db: AsyncSession, check_id: UUID, undecided_since: datetime
    ) -> list[Row[UUID, datetime, bool | None]]:
        """The check's runs in `latest_pass_artifacts` that passed, and the undecided
        ones since then: result id, result timestamp, whether it passed."""
        rows = await db.execute(
            select(
                LatestPassArtifact.check_result_id,
                LatestPassArtifact.check_result_timestamp,
                LatestPassArtifact.run_passed,
            )
            .where(
                LatestPassArtifact.check_id == check_id,
                or_(
                    LatestPassArtifact.run_passed.is_(True),
                    LatestPassArtifact.run_passed.is_(None)
                    & (LatestPassArtifact.check_result_timestamp > undecided_since),
                ),
            )
            .distinct()
        )
        return list(rows)

    @staticmethod
    async def decide_runs(
        db: AsyncSession, check_id: UUID, result_ids: Collection[UUID], passed: bool
    ) -> None:
        """Record whether these undecided runs of the check passed."""
        if not result_ids:
            return
        await db.execute(
            update(LatestPassArtifact)
            .where(
                LatestPassArtifact.check_id == check_id,
                LatestPassArtifact.check_result_id.in_(result_ids),
            )
            .values(run_passed=passed)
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
