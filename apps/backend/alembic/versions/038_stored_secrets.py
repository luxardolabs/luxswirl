"""stored secrets — a named value checks refer to, and where it may go.

`stored_secrets` holds each value encrypted, `stored_secret_agents` the agents it may
be given to, and `check_secrets` the checks whose reference to it was judged.

`agents.api_key_shown_at` is set while a person has been shown the agent's key, which
reads whatever the agent is served: such an agent is given no secret until it has a key
only it holds. An agent with a recovery secret fetches its own when a person makes one,
so an existing agent's is taken as its own; one with none on record is given no secret
at all.

Revision ID: 2b7f90c4d1e8
Revises: 7a4e1c93b5d8
Create Date: 2026-12-26

"""

import sqlalchemy as sa
from alembic import op

revision = "2b7f90c4d1e8"
down_revision = "7a4e1c93b5d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column(
            "api_key_shown_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When a person was shown the current key (NULL = only the agent has it)",
        ),
    )
    op.create_table(
        "stored_secrets",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "name",
            sa.String(64),
            nullable=False,
            unique=True,
            comment="What checks refer to it by; never changed",
        ),
        sa.Column(
            "value",
            sa.String(24_000),
            nullable=False,
            comment="The value, encrypted at rest and answered to no one but the agents named",
        ),
        sa.Column(
            "value_set_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the value was last set",
        ),
        sa.Column(
            "description",
            sa.String(1000),
            nullable=True,
            comment="What it is for",
        ),
        sa.Column(
            "origins",
            sa.ARRAY(sa.String()),
            nullable=False,
            comment="Each scheme, host and port it may be sent to",
        ),
        sa.Column(
            "allow_unverified_tls",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether it may go where TLS does not prove who answers",
        ),
        sa.Column(
            "allow_scripts",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether it may be on an agent that runs scripts, which can read it",
        ),
        sa.Column(
            "editors_may_use",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether an editor may refer to it",
        ),
        sa.Column("created_by", sa.String(255), nullable=True, comment="Who made it"),
        sa.Column(
            "updated_by", sa.String(255), nullable=True, comment="Who last changed it"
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
    op.create_table(
        "stored_secret_agents",
        sa.Column(
            "secret_id",
            sa.Uuid(),
            sa.ForeignKey("stored_secrets.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The secret",
        ),
        sa.Column(
            "agent_id",
            sa.Uuid(),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The agent it may be given to",
        ),
    )
    op.create_index(
        "idx_stored_secret_agents_agent_id", "stored_secret_agents", ["agent_id"]
    )
    op.create_table(
        "check_secrets",
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The check that refers to it",
        ),
        sa.Column(
            "secret_id",
            sa.Uuid(),
            sa.ForeignKey("stored_secrets.id", ondelete="RESTRICT"),
            primary_key=True,
            comment="The secret, kept while a check refers to it",
        ),
        sa.Column(
            "by_admin",
            sa.Boolean(),
            nullable=False,
            comment="Whether an admin last set how the check uses it",
        ),
    )
    op.create_index("idx_check_secrets_secret_id", "check_secrets", ["secret_id"])


def downgrade() -> None:
    op.drop_table("check_secrets")
    op.drop_table("stored_secret_agents")
    op.drop_table("stored_secrets")
    op.drop_column("agents", "api_key_shown_at")
