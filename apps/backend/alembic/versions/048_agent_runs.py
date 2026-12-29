"""agent_runs — each run of an agent, from its start to how it ended.

The history starts here: the run each agent is in is recorded, from its last heartbeat
and the uptime that gave, but no earlier than the agent itself; earlier ones were never
stored. The server settles at its start what an older one heard after this ran. The
downgrade drops the table.

Revision ID: a4d7183f6e2c
Revises: 5e0c9a47d1b6
Create Date: 2026-12-28

"""

import sqlalchemy as sa
from alembic import op

revision = "a4d7183f6e2c"
down_revision = "5e0c9a47d1b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_runs",
        sa.Column(
            "agent_id",
            sa.Uuid(),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The agent",
        ),
        sa.Column(
            "run_id",
            sa.Uuid(),
            primary_key=True,
            comment="The run's id, as its heartbeats name it",
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When its process started: its first heartbeat, less the uptime it gave",
        ),
        sa.Column(
            "state",
            sa.String(20),
            nullable=False,
            comment="running, stopped (it said so), silent (it did not) or unknown (held out, or the server was being upgraded)",
        ),
        sa.Column(
            "ended_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When it said that it was stopping, else when it was last heard from; NULL while it runs",
        ),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
            comment="When the server first heard of the run",
        ),
    )
    op.execute(
        """
        INSERT INTO agent_runs (agent_id, run_id, started_at, state)
        SELECT id,
               CAST(agent_run_id AS uuid),
               GREATEST(
                   created_at,
                   last_seen - make_interval(secs => COALESCE(uptime_seconds, 0))
               ),
               'running'
          FROM agents
         WHERE status IS DISTINCT FROM 'offline'
           AND agent_run_id ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
        """
    )


def downgrade() -> None:
    op.drop_table("agent_runs")
