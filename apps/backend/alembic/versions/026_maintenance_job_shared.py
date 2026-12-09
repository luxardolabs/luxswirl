"""maintenance_job_shared — whether a queued job also stands for another request.

`MaintenanceJobCoreService.enqueue` answers a second request for the same
(kind, target) with the job already in flight, so one job can stand for two
users' requests while it keeps its first owner. `shared` records that: its owner
may no longer cancel it alone (that would withdraw the other user's accepted
request), and only an admin's request cancels it.

Revision ID: 9b4e2c7a1f63
Revises: 5c1e9a7b2d40
Create Date: 2026-12-09

"""

import sqlalchemy as sa
from alembic import op

revision = "9b4e2c7a1f63"
down_revision = "5c1e9a7b2d40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "maintenance_jobs",
        sa.Column(
            "shared",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Whether the job was also handed to another user's request",
        ),
    )


def downgrade() -> None:
    op.drop_column("maintenance_jobs", "shared")
