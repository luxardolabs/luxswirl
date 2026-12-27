"""
Shared script model - a synthetic script several checks run.
"""

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import UUIDBaseModel


class SharedScript(UUIDBaseModel):
    """Code that every synthetic check naming it runs, on every agent that check runs
    on. An admin's to make and change, as a check's own script is."""

    __tablename__ = "shared_scripts"

    name: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
        comment="What checks refer to it by; never changed",
    )

    description: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
        comment="What it checks, and the parameters it takes",
    )

    script_code: Mapped[str] = mapped_column(
        Text, nullable=False, comment="Python script code (Playwright async)"
    )

    created_by: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="Who made it"
    )

    updated_by: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="Who last changed it"
    )
