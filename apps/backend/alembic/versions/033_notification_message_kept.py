"""notification_message_kept — a notification's row keeps what it said.

The message of a notification stays on its row (`notification_logs.payload`) once its
delivery ended, each address in it cut to its host, so the log can say what was sent.
Rows whose delivery ended before keep none. Only the column's comment changes.

Revision ID: c81e4f7a2d90
Revises: b3f6d20c9a47
Create Date: 2026-12-24

"""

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


def downgrade() -> None:
    _comment(_COMMENT_BEFORE, _COMMENT)
