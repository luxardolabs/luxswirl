"""
Check run model - a check someone asked an agent to run once, now.
"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Boolean, ForeignKey, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encrypted_types import EncryptedJSON
from app.models.base_model import Base, str_enum
from app.models.enum_model import CheckRunStatus


class CheckRun(Base):
    """
    One run asked for: of a check that is not saved, or of a saved one.

    It is no job: a job's params and result are read by every signed-in user, and a
    check's body can hold a password or a script. The body is encrypted, and is gone
    once the agent has taken it; the row is deleted soon after the run ends.
    """

    __tablename__ = "check_runs"
    __table_args__ = (
        Index("idx_check_runs_agent_status", "agent_id", "status"),
        Index("idx_check_runs_expires_at", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)

    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        comment="The agent that runs it",
    )

    check_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="The saved check it is a run of (NULL = one that is not saved)",
    )

    requested_by: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="The user who asked, and who may read it",
    )

    token_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("api_tokens.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="The token it was asked with (NULL = from the web)",
    )

    is_synthetic: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        comment="Whether it runs a script, which is an admin's to ask for",
    )

    stored: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        comment="Whether its result is the saved check's own too",
    )

    status: Mapped[CheckRunStatus] = mapped_column(
        str_enum(CheckRunStatus, 20),
        nullable=False,
        default=CheckRunStatus.WAITING,
        comment="CheckRunStatus value (waiting, running, finished, failed)",
    )

    timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="The longest one attempt may take"
    )

    body: Mapped[dict[str, Any] | None] = mapped_column(
        EncryptedJSON,
        nullable=True,
        comment="The check as the agent runs it, encrypted at rest (NULL once taken)",
    )

    result: Mapped[dict[str, Any] | None] = mapped_column(
        EncryptedJSON,
        nullable=True,
        comment="What the agent answered, encrypted at rest",
    )

    keeps_answer: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        comment="Whether the check, as handed over, keeps the start of a failed answer",
    )

    will_retry: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        comment="Whether the result is a first attempt the agent tries again",
    )

    error: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="Why it has no result"
    )

    requested_at: Mapped[datetime] = mapped_column(nullable=False)

    started_at: Mapped[datetime | None] = mapped_column(nullable=True)

    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)

    expires_at: Mapped[datetime] = mapped_column(
        nullable=False, comment="When a run still open is given up"
    )
