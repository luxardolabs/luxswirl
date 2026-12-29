"""
Agent run model - one run of an agent, from when its process started to how it ended.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, LenientStrEnum
from app.models.enum_model import AgentRunState


class AgentRun(Base):
    """
    A run of an agent: one process, from its start to its end.

    Written by the first heartbeat that names the run, by the one that says it is
    stopping, and by the first of the run after it (`record_run`), never by an ordinary
    heartbeat; and by each action that holds its agent out (`hold_run`). While the agent
    is silent its run stays `running` here: whether it went silent is judged as it is
    read (`AgentRunCoreService`), since the same run may be heard again. An agent keeps
    its newest `RUNS_KEPT`.
    """

    __tablename__ = "agent_runs"

    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The agent",
    )

    run_id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, comment="The run's id, as its heartbeats name it"
    )

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="When its process started: its first heartbeat, less the uptime it gave",
    )

    # None for a state this release does not know (a later one's, after a rollback).
    state: Mapped[AgentRunState | None] = mapped_column(
        LenientStrEnum(AgentRunState, 20),
        nullable=False,
        comment="running, stopped (it said so), silent (it did not) or unknown (held out, or the server was being upgraded)",
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When it said that it was stopping, else when it was last heard from; NULL while it runs",
    )

    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="When the server first heard of the run",
    )
