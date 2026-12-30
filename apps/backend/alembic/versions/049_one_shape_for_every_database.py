"""one_shape_for_every_database — what 1.0.21 made otherwise, as every later release does.

The first migration was rewritten after 1.0.21, and a database made by that release never
runs it again. It keeps two things of the old one:

- `agents.first_seen` and `last_seen` default to the moment the table was made, not to
  the moment of the insert. The server always gives both, so no agent has a wrong one.
- 34 primary keys, foreign keys, a unique key and a check have PostgreSQL's own names,
  not the ones of the models, which a later migration or a comparison looks for.

Only the old form is changed: a database that has not got it is left as it is, and no
row is read or written. Each change takes the whole of its table for a moment, and is a
transaction of its own, so that no request that uses two of the tables crosses with it;
a run that ends between two leaves the rest to the next one. The downgrade leaves both
as they are now: the release before reads neither.

Revision ID: c8b05e2d9f41
Revises: a7c05e1d94b3
Create Date: 2026-12-28

"""

import sqlalchemy as sa
from alembic import op

revision = "c8b05e2d9f41"
down_revision = "a7c05e1d94b3"
branch_labels = None
depends_on = None

# Each constraint's table, its name in a database made by 1.0.21, and the models' own.
RENAMED = (
    (
        "agent_metrics",
        "agent_metrics_agent_id_fkey",
        "fk_agent_metrics_agent_id_agents",
    ),
    ("agent_metrics", "agent_metrics_pkey", "pk_agent_metrics"),
    ("agents", "agents_pkey", "pk_agents"),
    (
        "alert_check_mappings",
        "alert_check_mappings_alert_id_fkey",
        "fk_alert_check_mappings_alert_id_alerts",
    ),
    (
        "alert_check_mappings",
        "alert_check_mappings_check_id_fkey",
        "fk_alert_check_mappings_check_id_checks",
    ),
    ("alert_check_mappings", "alert_check_mappings_pkey", "pk_alert_check_mappings"),
    (
        "alert_notification_mappings",
        "alert_notification_mappings_alert_id_fkey",
        "fk_alert_notification_mappings_alert_id_alerts",
    ),
    (
        "alert_notification_mappings",
        "alert_notification_mappings_notification_provider_id_fkey",
        "fk_alert_notification_mappings_notification_provider_id_41fe",
    ),
    (
        "alert_notification_mappings",
        "alert_notification_mappings_pkey",
        "pk_alert_notification_mappings",
    ),
    ("alerts", "alerts_pkey", "pk_alerts"),
    (
        "check_artifacts",
        "check_artifacts_check_id_fkey",
        "fk_check_artifacts_check_id_checks",
    ),
    ("check_artifacts", "check_artifacts_pkey", "pk_check_artifacts"),
    (
        "check_results",
        "ck_latency_non_negative",
        "ck_check_results_ck_latency_non_negative",
    ),
    (
        "check_results",
        "check_results_agent_id_fkey",
        "fk_check_results_agent_id_agents",
    ),
    (
        "check_results",
        "check_results_check_id_fkey",
        "fk_check_results_check_id_checks",
    ),
    ("check_results", "check_results_pkey", "pk_check_results"),
    ("checks", "checks_agent_id_fkey", "fk_checks_agent_id_agents"),
    (
        "checks",
        "checks_depends_on_check_id_fkey",
        "fk_checks_depends_on_check_id_checks",
    ),
    ("checks", "checks_pkey", "pk_checks"),
    ("job_configurations", "job_configurations_pkey", "pk_job_configurations"),
    (
        "job_configurations",
        "job_configurations_job_key_key",
        "uq_job_configurations_job_key",
    ),
    ("job_executions", "job_executions_pkey", "pk_job_executions"),
    ("jobs", "jobs_pkey", "pk_jobs"),
    ("maintenance_jobs", "maintenance_jobs_pkey", "pk_maintenance_jobs"),
    (
        "notification_logs",
        "notification_logs_alert_id_fkey",
        "fk_notification_logs_alert_id_alerts",
    ),
    (
        "notification_logs",
        "notification_logs_notification_provider_id_fkey",
        "fk_notification_logs_notification_provider_id_notificat_c31e",
    ),
    ("notification_logs", "notification_logs_pkey", "pk_notification_logs"),
    (
        "notification_providers",
        "notification_providers_pkey",
        "pk_notification_providers",
    ),
    ("registration_keys", "registration_keys_pkey", "pk_registration_keys"),
    ("sessions", "sessions_user_id_fkey", "fk_sessions_user_id_users"),
    ("sessions", "sessions_pkey", "pk_sessions"),
    ("settings", "settings_pkey", "pk_settings"),
    ("status_pages", "status_pages_pkey", "pk_status_pages"),
    ("users", "users_pkey", "pk_users"),
)
_SEEN = ("first_seen", "last_seen")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _change_old_form()


def _change_old_form() -> None:
    connection = op.get_bind()
    defaults = {
        row.column_name: row.column_default
        for row in connection.execute(
            sa.text(
                "SELECT column_name, column_default FROM information_schema.columns"
                " WHERE table_schema = current_schema() AND table_name = 'agents'"
            )
        )
    }
    for column in _SEEN:
        if defaults[column] != "now()":
            op.alter_column("agents", column, server_default=sa.func.now())
    named = {
        (table, name)
        for table, name in connection.execute(
            sa.text(
                "SELECT conrelid::regclass::text, conname::text FROM pg_constraint"
                " WHERE connamespace = current_schema()::regnamespace"
            )
        )
    }
    for table, old, new in RENAMED:
        if (table, old) in named and (table, new) not in named:
            op.execute(sa.text(f"ALTER TABLE {table} RENAME CONSTRAINT {old} TO {new}"))


def downgrade() -> None:
    """Nothing: see above."""
