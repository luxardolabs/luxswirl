"""platform_problems — what is wrong with LuxSwirl itself, for its own alerts.

`platform_problems` keeps each problem from when it began to when it was over, and
`notification_logs.platform_problem_id` names the one a notification is about. The
agent's row gains what its container holds of its limits and when its dead letters last
grew; a notification provider's, its last test.

`alert.default_consecutive_failures` moves from 1 to 3 where it is still 1: nothing read
it, and each new alert started from 3 whatever it said, so an install goes on as it did.

An earlier release knows none of it, and cannot list an alert whose trigger it does not
know. So the downgrade deletes (softly) each platform_health alert, whose notifications
still waiting are then not sent, and the scheduler job that watches, which would fail there
at every run: coming forward again starts from an install with neither.

Revision ID: c3d81f5a9e27
Revises: 41c7a2e95b08
Create Date: 2026-12-27

"""

import sqlalchemy as sa
from alembic import op

revision = "c3d81f5a9e27"
down_revision = "41c7a2e95b08"
branch_labels = None
depends_on = None

_TRIGGERS = "Type of trigger (status_change, threshold, repeated_failure, ssl_cert_expiry, no_data, agent_offline{})"
_AGENT_FIGURES = {
    "container_processes": "Processes and threads its container holds",
    "container_process_limit": "The most its container may hold (NULL = no limit, or not said)",
    "container_memory_mb": "Memory its container holds, in MiB",
    "container_memory_limit_mb": "The most memory its container may hold, in MiB (NULL = no limit, or not said)",
}


def _start_new_alerts_from_three() -> None:
    op.execute(
        "UPDATE settings SET value = jsonb_set(CAST(value AS jsonb), '{value}', '3') "
        "WHERE key = 'alert.default_consecutive_failures' "
        "AND CAST(value AS jsonb) -> 'value' = '1'"
    )


def upgrade() -> None:
    op.create_table(
        "platform_problems",
        sa.Column("id", sa.Uuid(), primary_key=True, comment="UUID primary key"),
        sa.Column(
            "kind",
            sa.String(50),
            nullable=False,
            comment="What is wrong (agent_near_limit, agent_losing_results, agent_backlog, provider_failing, job_failing, alerting_stuck)",
        ),
        sa.Column(
            "subject_key",
            sa.String(255),
            nullable=False,
            comment="What it is about: an agent's or a provider's id, a job's key, or a queue's name",
        ),
        sa.Column(
            "subject_id",
            sa.Uuid(),
            nullable=True,
            comment="The agent or the notification provider it is about (NULL for a job or a queue)",
        ),
        sa.Column(
            "subject_name",
            sa.String(255),
            nullable=False,
            comment="What a notification calls it",
        ),
        sa.Column(
            "detail",
            sa.Text(),
            nullable=False,
            comment="What is wrong, in words, as last seen",
        ),
        sa.Column(
            "marker",
            sa.String(255),
            nullable=True,
            comment="What must stay as it is for the problem to last (the oldest row of a queue); another value is progress",
        ),
        sa.Column(
            "began_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When it was first so",
        ),
        sa.Column(
            "opened_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it had lasted long enough to be told of (NULL = not yet)",
        ),
        sa.Column(
            "clear_since",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Since when it is not so any more, while that may not last",
        ),
        sa.Column(
            "ended_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it was over (NULL while it goes on)",
        ),
        sa.Column(
            "is_withdrawn",
            sa.Boolean(),
            nullable=False,
            server_default="false",
            comment="Over since what it is about was switched off or deleted, not since it was well: no end is told",
        ),
        sa.Column(
            "snoozed_until",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Until when nobody is told of it",
        ),
        sa.Column(
            "held_by",
            sa.String(255),
            nullable=True,
            comment="The maintenance window that holds what there is to tell of it",
        ),
    )
    op.create_index(
        "uq_platform_problems_going_on",
        "platform_problems",
        ["kind", "subject_key"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index("idx_platform_problems_ended_at", "platform_problems", ["ended_at"])
    op.add_column(
        "notification_logs",
        sa.Column(
            "platform_problem_id",
            sa.Uuid(),
            nullable=True,
            comment="Problem of LuxSwirl's own a platform_health notification is about (NULL for the others)",
        ),
    )
    op.create_index(
        "idx_notification_logs_platform_problem",
        "notification_logs",
        ["platform_problem_id"],
        postgresql_where=sa.text("platform_problem_id IS NOT NULL"),
    )
    op.add_column(
        "agents",
        sa.Column(
            "dead_letters_grew_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When a heartbeat last said that there were more dead letters than before",
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "dead_letters_ever",
            sa.BigInteger(),
            nullable=True,
            comment="Report batches it ever dead-lettered, those it dropped since among them",
        ),
    )
    for name, comment in _AGENT_FIGURES.items():
        op.add_column(
            "agents", sa.Column(name, sa.Integer(), nullable=True, comment=comment)
        )
    op.add_column(
        "notification_providers",
        sa.Column(
            "last_test_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When somebody last sent a test through it",
        ),
    )
    op.add_column(
        "notification_providers",
        sa.Column(
            "last_test_error",
            sa.String(500),
            nullable=True,
            comment="Why that test failed (NULL = it was sent)",
        ),
    )
    op.alter_column(
        "alerts",
        "trigger_type",
        existing_type=sa.String(50),
        existing_nullable=False,
        comment=_TRIGGERS.format(", platform_health"),
        existing_comment=_TRIGGERS.format(""),
    )
    _start_new_alerts_from_three()


def downgrade() -> None:
    op.execute(
        "UPDATE alerts SET deleted_at = now() "
        "WHERE trigger_type = 'platform_health' AND deleted_at IS NULL"
    )
    op.execute("DELETE FROM job_configurations WHERE job_key = 'watch_platform'")
    # The default stays: the release before read it no more than it did a 1.
    op.alter_column(
        "alerts",
        "trigger_type",
        existing_type=sa.String(50),
        existing_nullable=False,
        comment=_TRIGGERS.format(""),
        existing_comment=_TRIGGERS.format(", platform_health"),
    )
    op.drop_column("notification_providers", "last_test_error")
    op.drop_column("notification_providers", "last_test_at")
    for name in reversed(_AGENT_FIGURES):
        op.drop_column("agents", name)
    op.drop_column("agents", "dead_letters_ever")
    op.drop_column("agents", "dead_letters_grew_at")
    op.drop_index(
        "idx_notification_logs_platform_problem", table_name="notification_logs"
    )
    op.drop_column("notification_logs", "platform_problem_id")
    op.drop_table("platform_problems")
