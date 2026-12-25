"""notification_message_kept — a notification's row keeps what it said.

The message of a notification stays on its row (`notification_logs.payload`) once its
delivery ended, each address in it cut to its host, so the log can say what was sent.
Rows whose delivery ended before keep none.

It changes column comments alone: that one, and five that did not say what their
columns hold (an agent's totals run since it started, and who made or revoked a
registration key is recorded).

Revision ID: c81e4f7a2d90
Revises: b3f6d20c9a47
Create Date: 2026-12-24

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c81e4f7a2d90"
down_revision = "b3f6d20c9a47"
branch_labels = None
depends_on = None

_COMMENT = (
    "The notification (NotificationContext): what to deliver, then, once delivery "
    "ends, what it said, each address in it cut to its host"
)
_COMMENT_BEFORE = (
    "The notification to deliver (NotificationContext) while it awaits delivery; "
    "cleared once delivery ends"
)


# (table, column, type, comment, comment before)
_OTHERS = (
    (
        "agent_metrics",
        "checks_executed",
        sa.Integer(),
        "Checks executed since agent start",
        "Checks executed since last heartbeat",
    ),
    (
        "agent_metrics",
        "checks_succeeded",
        sa.Integer(),
        "Successful checks since agent start",
        "Successful checks since last heartbeat",
    ),
    (
        "agent_metrics",
        "checks_failed",
        sa.Integer(),
        "Failed checks since agent start",
        "Failed checks since last heartbeat",
    ),
    (
        "registration_keys",
        "created_by",
        sa.String(255),
        "Admin user who created this key",
        "Admin user who created this key (future use)",
    ),
    (
        "registration_keys",
        "revoked_by",
        sa.String(255),
        "Admin user who revoked this key",
        "Admin user who revoked this key (future use)",
    ),
)


def _comment_others(*, back: bool) -> None:
    for table, column, kind, comment, before in _OTHERS:
        op.alter_column(
            table,
            column,
            existing_type=kind,
            existing_nullable=True,
            comment=before if back else comment,
            existing_comment=comment if back else before,
        )


def _comment(comment: str, before: str) -> None:
    op.alter_column(
        "notification_logs",
        "payload",
        existing_type=JSONB(),
        existing_nullable=True,
        comment=comment,
        existing_comment=before,
    )


def upgrade() -> None:
    _comment(_COMMENT, _COMMENT_BEFORE)
    _comment_others(back=False)


def downgrade() -> None:
    _comment_others(back=True)
    _comment(_COMMENT_BEFORE, _COMMENT)
