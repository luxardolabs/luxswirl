"""
Maintenance window model - planned work, while which notifications are held.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base, UUIDBaseModel, str_enum
from app.models.enum_model import MaintenanceWindowKind

maintenance_window_checks = Table(
    "maintenance_window_checks",
    Base.metadata,
    Column(
        "window_id",
        Uuid,
        ForeignKey("maintenance_windows.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The window",
    ),
    Column(
        "check_id",
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="A check it names",
    ),
)

maintenance_window_agents = Table(
    "maintenance_window_agents",
    Base.metadata,
    Column(
        "window_id",
        Uuid,
        ForeignKey("maintenance_windows.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The window",
    ),
    Column(
        "agent_id",
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="An agent it names",
    ),
)


class MaintenanceWindow(UUIDBaseModel):
    """
    Maintenance window model - when it is open, and what it covers.

    A one-off window has `starts_at` and `ends_at`; a weekly one opens on its
    `days` at `start_time` in `time_zone`, for `duration_minutes`
    (`app/core/maintenance_schedule.py`). It covers the checks and agents it names,
    those with one of its tags, what runs on those agents and, when it asks for them,
    the checks below any of these (`MaintenanceCoverCoreService`).
    """

    __tablename__ = "maintenance_windows"
    __table_args__ = (Index("idx_maintenance_windows_ends_at", "ends_at"),)

    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="What it is called where a notification it held is shown",
    )

    kind: Mapped[MaintenanceWindowKind] = mapped_column(
        str_enum(MaintenanceWindowKind, 20),
        nullable=False,
        comment="How often it opens (once, weekly)",
    )

    starts_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When a one-off window opens (NULL for a weekly one)",
    )

    ends_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When a one-off window closes (NULL for a weekly one)",
    )

    days: Mapped[list[str]] = mapped_column(
        ARRAY(String(10)),
        nullable=False,
        default=list,
        server_default="{}",
        comment="The days a weekly window opens on, by name",
    )

    start_time: Mapped[str | None] = mapped_column(
        String(5),
        nullable=True,
        comment="When on those days it opens, HH:MM in its time zone",
    )

    duration_minutes: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="How long a weekly window stays open, in elapsed time",
    )

    time_zone: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="IANA time zone its times are read and shown in",
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When somebody last ended it early: the opening this falls in closed then",
    )

    tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(100)),
        nullable=False,
        default=list,
        server_default="{}",
        comment="It covers every check and agent with one of these",
    )

    include_dependents: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="Whether it covers the checks that depend on a covered one, at any distance",
    )

    show_on_status_pages: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="Whether a status page that shows a check it covers says so",
    )

    public_text: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="What a status page says of it: all it shows besides its times",
    )

    created_by: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="Username of who made it",
    )

    @property
    def is_weekly(self) -> bool:
        return self.kind == MaintenanceWindowKind.WEEKLY


class MaintenanceHold(UUIDBaseModel):
    """
    Maintenance hold model - a notification a window kept from being sent.

    It says what was held, which no notification row does: a row would make the
    outage look told. While `released_at` is NULL the alert is to be judged again
    on its subject once no window covers it (`MaintenanceHoldCoreService`).
    """

    __tablename__ = "maintenance_holds"
    __table_args__ = (
        Index(
            "idx_maintenance_holds_open",
            "alert_id",
            "check_id",
            postgresql_where="released_at IS NULL",
        ),
        Index("idx_maintenance_holds_check", "check_id"),
        Index("idx_maintenance_holds_agent", "agent_id"),
        Index("idx_maintenance_holds_window", "window_id"),
        Index("idx_maintenance_holds_released_at", "released_at"),
    )

    alert_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("alerts.id", ondelete="CASCADE"),
        nullable=False,
        comment="The alert that would have told",
    )

    check_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        nullable=True,
        comment="The check it is about (NULL for an agent gone silent)",
    )

    agent_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=True,
        comment="The agent it is about, or that alone was covered of those that run the check",
    )

    window_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("maintenance_windows.id", ondelete="SET NULL"),
        nullable=True,
        comment="The window that held it (NULL once deleted)",
    )

    window_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="The window's name as it held it",
    )

    since: Mapped[datetime] = mapped_column(
        nullable=False,
        comment="When what it held was measured",
    )

    uncovered_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When it was first seen that no window holds it any longer (NULL while one does)",
    )

    released_at: Mapped[datetime | None] = mapped_column(
        nullable=True,
        comment="When it ended: the alert was judged again, or there was nothing left to tell",
    )

    @property
    def ended_at(self) -> datetime | None:
        """When it held no more: judged again, or, for one that nothing has spoken for
        since, when its window let go of it."""
        return self.released_at or self.uncovered_at
