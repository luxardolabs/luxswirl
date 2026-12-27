"""
Stored secret models - a named value checks refer to, where it may go, and the checks
that refer to it.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Boolean,
    ForeignKey,
    Index,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.encrypted_types import EncryptedString
from app.models.base_model import Base, UUIDBaseModel


class StoredSecret(UUIDBaseModel):
    """A credential kept once, that checks name instead of holding.

    Its value is read by what serves an agent its checks and by nothing else: no page,
    API, MCP or export answer has a field for it.
    """

    __tablename__ = "stored_secrets"

    name: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
        comment="What checks refer to it by; never changed",
    )

    # Room for the token of 4,096 characters of four bytes each.
    value: Mapped[str] = mapped_column(
        EncryptedString(24_000),
        nullable=False,
        comment="The value, encrypted at rest and answered to no one but the agents named",
    )

    value_set_at: Mapped[datetime] = mapped_column(
        nullable=False,
        comment="When the value was last set",
    )

    description: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
        comment="What it is for",
    )

    origins: Mapped[list[str]] = mapped_column(
        ARRAY(String),
        nullable=False,
        comment="Each scheme, host and port it may be sent to",
    )

    allow_unverified_tls: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="Whether it may go where TLS does not prove who answers",
    )

    allow_scripts: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="Whether it may be on an agent that runs scripts, which can read it",
    )

    editors_may_use: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="false",
        comment="Whether an editor may refer to it",
    )

    created_by: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="Who made it"
    )

    updated_by: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="Who last changed it"
    )

    def __repr__(self) -> str:
        """Never the value."""
        return f"<StoredSecret(id={self.id}, name={self.name!r})>"


class StoredSecretAgent(Base):
    """An agent a secret may be given to."""

    __tablename__ = "stored_secret_agents"
    __table_args__ = (Index("idx_stored_secret_agents_agent_id", "agent_id"),)

    secret_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("stored_secrets.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The secret",
    )

    agent_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The agent it may be given to",
    )


class CheckSecret(Base):
    """A check's reference to a secret, as it was judged when it was saved. A reference
    with no row here was never judged, and is given nothing."""

    __tablename__ = "check_secrets"
    __table_args__ = (Index("idx_check_secrets_secret_id", "secret_id"),)

    check_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("checks.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The check that refers to it",
    )

    secret_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("stored_secrets.id", ondelete="RESTRICT"),
        primary_key=True,
        comment="The secret, kept while a check refers to it",
    )

    by_admin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        comment="Whether an admin last set how the check uses it",
    )
