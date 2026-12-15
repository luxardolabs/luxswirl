"""user_devices_valid_after — the cut-off for a user's sign-in device cookies.

A browser that signs in holds a device cookie (the admin bootstrap's
device-cookie protocol), which spares it the lockout every untrusted client of
the account shares. Every password set (a change, an admin's reset, a recovery
reset) stamps `devices_valid_after`, and a device cookie issued before it is no
longer trusted. A logout does not move it. NULL for every user at first: their
browsers hold no device cookie yet.

Revision ID: 9c4f2a6d8e13
Revises: 7b3e0c91a5f2
Create Date: 2026-12-15

"""

import sqlalchemy as sa
from alembic import op

revision = "9c4f2a6d8e13"
down_revision = "7b3e0c91a5f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "devices_valid_after",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Device cookies issued before this are no longer trusted (set by every password set)",
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "devices_valid_after")
