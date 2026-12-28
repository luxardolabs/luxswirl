"""latest_pass_artifacts — what a browser recorded in each check's newest passing run.

A passing run's screenshot and trace are kept for its check's newest one alone. They
go here, where a newer run's take their place; `check_artifacts` holds a failed run's.
What was stored there before is left to the retention.

The downgrade moves what the table holds to `check_artifacts`, where the earlier release
reads it and its retention deletes it, and drops the table. That release stores every
run's again.

Revision ID: 9b27e4d1a6c3
Revises: 9b2e64d0f713
Create Date: 2026-12-27

"""

import sqlalchemy as sa
from alembic import op

revision = "9b27e4d1a6c3"
down_revision = "9b2e64d0f713"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "latest_pass_artifacts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "check_id",
            sa.Uuid(),
            sa.ForeignKey("checks.id", ondelete="CASCADE"),
            nullable=False,
            comment="The check whose run it was",
        ),
        sa.Column(
            "agent_id",
            sa.Uuid(),
            nullable=False,
            comment="The agent that sent it (no FK: it goes with its check)",
        ),
        sa.Column(
            "check_result_id",
            sa.Uuid(),
            nullable=False,
            comment="The run's result (no FK: check_results is a hypertable)",
        ),
        sa.Column(
            "check_result_timestamp",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="The run's result's timestamp, which says which run is the newest",
        ),
        sa.Column(
            "run_passed",
            sa.Boolean(),
            nullable=True,
            comment="Whether the run passed (NULL = its result is not stored yet)",
        ),
        sa.Column(
            "artifact_type",
            sa.String(20),
            nullable=False,
            comment="Type: screenshot, trace, video, har",
        ),
        sa.Column(
            "content_type",
            sa.String(50),
            nullable=False,
            comment="MIME type the artifact is served with",
        ),
        sa.Column(
            "filename",
            sa.String(255),
            nullable=False,
            comment="Original filename for download",
        ),
        sa.Column(
            "size_bytes",
            sa.Integer(),
            nullable=False,
            comment="Size of binary data in bytes",
        ),
        sa.Column(
            "data", sa.LargeBinary(), nullable=False, comment="Binary artifact data"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
            comment="When it was stored",
        ),
    )
    op.create_index(
        "idx_latest_pass_artifacts_check_result",
        "latest_pass_artifacts",
        ["check_id", "check_result_id"],
    )
    op.create_index(
        "idx_latest_pass_artifacts_created", "latest_pass_artifacts", ["created_at"]
    )
    op.create_index(
        "idx_latest_pass_artifacts_undecided",
        "latest_pass_artifacts",
        ["check_id", "created_at"],
        postgresql_where=sa.text("run_passed IS NULL"),
    )


def downgrade() -> None:
    op.execute(
        """
        INSERT INTO check_artifacts (
            id, check_id, check_result_id, check_result_timestamp, artifact_type,
            content_type, filename, size_bytes, data, created_at, updated_at
        )
        SELECT id, check_id, check_result_id, check_result_timestamp, artifact_type,
               content_type, filename, size_bytes, data, created_at, created_at
        FROM latest_pass_artifacts
        """
    )
    op.drop_table("latest_pass_artifacts")
