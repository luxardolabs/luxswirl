"""
LatestPassArtifact model - what a browser recorded in each check's newest passing run.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.models.base_model import Base, TableNameMixin, str_enum
from app.models.enum_model import ArtifactContentType, CheckArtifactType


class LatestPassArtifact(Base, TableNameMixin):
    """
    A screenshot or trace of a check's newest passing run.

    A plain table and not `check_artifacts`: every passing run writes here and deletes
    what the one before it wrote, so its space is used again, while the hypertable's
    chunks, one a day and compressed, take no deletes. A run whose result is not stored
    yet waits here too, undecided (`run_passed` NULL), and one that turns out to have
    failed stays until the retention deletes it.
    """

    __table_args__ = (
        Index("idx_latest_pass_artifacts_check_result", "check_id", "check_result_id"),
        Index("idx_latest_pass_artifacts_created", "created_at"),
        Index(
            "idx_latest_pass_artifacts_undecided",
            "check_id",
            "created_at",
            postgresql_where="run_passed IS NULL",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=False,
        comment="The check whose run it was",
    )

    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        nullable=False,
        comment="The agent that sent it (no FK: it goes with its check)",
    )

    check_result_id: Mapped[UUID] = mapped_column(
        Uuid,
        nullable=False,
        comment="The run's result (no FK: check_results is a hypertable)",
    )

    check_result_timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="The run's result's timestamp, which says which run is the newest",
    )

    run_passed: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
        comment="Whether the run passed (NULL = its result is not stored yet)",
    )

    artifact_type: Mapped[CheckArtifactType] = mapped_column(
        str_enum(CheckArtifactType, 20),
        nullable=False,
        comment="Type: screenshot, trace, video, har",
    )

    content_type: Mapped[ArtifactContentType] = mapped_column(
        str_enum(ArtifactContentType, 50),
        nullable=False,
        comment="MIME type the artifact is served with",
    )

    filename: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="Original filename for download"
    )

    size_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="Size of binary data in bytes"
    )

    data: Mapped[bytes] = mapped_column(
        LargeBinary, nullable=False, comment="Binary artifact data"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
        comment="When it was stored",
    )

    def __repr__(self) -> str:
        return (
            f"<LatestPassArtifact(id={self.id}, check_id={self.check_id}, "
            f"type={self.artifact_type}, size={self.size_bytes})>"
        )
