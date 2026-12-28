"""outside_watches — the address the server calls to say that it is alive.

One row at most. The address is a credential, so it is stored encrypted. An earlier
release knows nothing of it and calls nobody, which whatever watches there then tells.

Revision ID: 9b2e64d0f713
Revises: c3d81f5a9e27
Create Date: 2026-12-27

"""

import sqlalchemy as sa
from alembic import op

revision = "9b2e64d0f713"
down_revision = "c3d81f5a9e27"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outside_watches",
        sa.Column(
            "id",
            sa.Uuid(),
            primary_key=True,
            comment="The same for every install: there is one row at most",
        ),
        sa.Column(
            "url",
            sa.String(8192),
            nullable=False,
            comment="The address called, encrypted at rest",
        ),
        sa.Column(
            "interval_minutes",
            sa.Integer(),
            nullable=False,
            comment="How often it is called",
        ),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            nullable=False,
            server_default="true",
            comment="Whether it is called",
        ),
        sa.Column(
            "last_called_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it was last called, answered or not",
        ),
        sa.Column(
            "last_answered_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it last took a call",
        ),
        sa.Column(
            "last_error",
            sa.String(500),
            nullable=True,
            comment="Why the last call failed (NULL = it did not)",
        ),
        sa.Column(
            "held_back",
            sa.String(1000),
            nullable=True,
            comment="Why it is not called now: what is wrong with alerting (NULL = nothing)",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="Timestamp when record was created",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="Timestamp when record was last updated",
        ),
    )


def downgrade() -> None:
    op.drop_table("outside_watches")
