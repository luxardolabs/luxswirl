"""idx_notification_logs_alert_check — an alert's last notification about a check.

Read up to several times for each result an alert decides; without an index on both, each
read went through every row of the alert.

Revision ID: c3d81f6a9e27
Revises: b7e20f5a3c94
Create Date: 2027-01-01

"""

from alembic import op

revision = "c3d81f6a9e27"
down_revision = "b7e20f5a3c94"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_notification_logs_alert_check",
        "notification_logs",
        ["alert_id", "check_id", "sent_at", "decision_seq"],
    )


def downgrade() -> None:
    op.drop_index("idx_notification_logs_alert_check", table_name="notification_logs")
