"""heartbeat_groups, heartbeat_group_members — one key for a group of jobs, and the
heartbeat of each by its name.

A release before this one knows neither table. Its heartbeats made by a group's key are
ordinary ones there, called at their own addresses, and a call by the group's key is
answered 404. The downgrade drops both and keeps the heartbeats.

Revision ID: e4a91d6c0b57
Revises: 3b8f20c6d9e1
Create Date: 2026-12-30

"""

import sqlalchemy as sa
from alembic import op

revision = "e4a91d6c0b57"
down_revision = "3b8f20c6d9e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "heartbeat_groups",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "name",
            sa.String(100),
            nullable=False,
            unique=True,
            comment="What the group is called",
        ),
        sa.Column(
            "description", sa.Text(), nullable=True, comment="What its jobs are"
        ),
        sa.Column(
            "key_hash",
            sa.String(64),
            nullable=True,
            unique=True,
            comment="SHA-256 of the key in the address its jobs call (NULL = revoked)",
        ),
        sa.Column(
            "key",
            sa.String(1000),
            nullable=True,
            comment="The key itself, encrypted at rest, to show it again (NULL = revoked)",
        ),
        sa.Column(
            "key_set_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the key was last made, replaced or revoked",
        ),
        sa.Column(
            "defaults",
            sa.JSON(),
            nullable=False,
            comment="The settings of a heartbeat the key makes, as HeartbeatGroupDefaults validated them",
        ),
        sa.Column(
            "max_heartbeats",
            sa.Integer(),
            nullable=False,
            comment="How many heartbeats the group holds at most",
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
        "heartbeat_group_members",
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("heartbeats.check_id", ondelete="CASCADE"),
            primary_key=True,
            comment="The heartbeat: one is in one group at most",
        ),
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey("heartbeat_groups.id", ondelete="CASCADE"),
            nullable=False,
            comment="The group whose key calls it",
        ),
        sa.Column(
            "called_as",
            sa.String(255),
            nullable=False,
            comment="Its name in the address its job calls",
        ),
        sa.Column(
            "made_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When its first call made it",
        ),
        sa.Column(
            "made_from",
            sa.String(45),
            nullable=True,
            comment="The address its first call came from",
        ),
        sa.Column(
            "told_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the news that it was made went out, or there was nobody to tell (NULL = not yet)",
        ),
        sa.UniqueConstraint(
            "group_id", "called_as", name="uq_heartbeat_group_members_name"
        ),
    )


def downgrade() -> None:
    op.drop_table("heartbeat_group_members")
    op.drop_table("heartbeat_groups")
