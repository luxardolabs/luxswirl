"""drop_average_duration — a job's row holds no mean run time.

Nothing ever wrote `job_configurations.average_duration`: each answer reads the mean
from the job's runs, `job_executions`. The downgrade adds the column back, empty as it
was, for the release before, whose server does not start without it.

Revision ID: 5e0c9a47d1b6
Revises: 9b27e4d1a6c3
Create Date: 2026-12-28

"""

import sqlalchemy as sa
from alembic import op

revision = "5e0c9a47d1b6"
down_revision = "9b27e4d1a6c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("job_configurations", "average_duration")


def downgrade() -> None:
    op.add_column(
        "job_configurations",
        sa.Column(
            "average_duration",
            sa.Float(),
            nullable=True,
            comment="Average execution duration in seconds",
        ),
    )
