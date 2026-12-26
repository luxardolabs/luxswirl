"""
Default job configurations for the LuxSwirl scheduler.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import settings

# Job categories (string constants - no enum needed for simple cases)
CATEGORY_CLEANUP = "cleanup"
CATEGORY_MONITORING = "monitoring"
CATEGORY_SYSTEM = "system"

# Trigger types
TRIGGER_INTERVAL = "interval"
TRIGGER_CRON = "cron"
TRIGGER_MANUAL = "manual"

# The maintenance job, and how often the server's configuration has it run.
MAINTENANCE_JOB = "database_maintenance"
MAINTENANCE_INTERVAL_SECONDS = (
    settings.server.database_maintenance_interval_hours * 3600
)

# Initial job configurations to create on first startup
DEFAULT_JOB_CONFIGURATIONS: list[dict[str, Any]] = [
    # ==========================================================================
    # CLEANUP JOBS
    # ==========================================================================
    # Cleanup old job executions - daily at 2 AM UTC
    {
        "job_key": "cleanup_job_executions",
        "function_name": "cleanup_old_job_executions",
        "display_name": "Cleanup Old Job Executions",
        "description": "Delete job execution records older than 90 days to keep the database trim",
        "category": CATEGORY_CLEANUP,
        "enabled": True,
        "parameters": {"days_to_keep": 90},
        "trigger_type": TRIGGER_CRON,
        "cron_expression": "0 2 * * *",  # Daily at 2 AM
        "next_run_at": datetime.now(UTC).replace(
            hour=2, minute=0, second=0, microsecond=0
        )
        + timedelta(days=1),
        "max_runtime_seconds": 300,
        "notify_on_failure": True,
    },
    # Cleanup old notification logs - daily at 2:30 AM UTC
    {
        "job_key": "cleanup_notification_logs",
        "function_name": "cleanup_notification_logs",
        "display_name": "Cleanup Old Notification Logs",
        "description": "Delete notification log records older than the Notification Logs Retention setting",
        "category": CATEGORY_CLEANUP,
        "enabled": True,
        "trigger_type": TRIGGER_CRON,
        "cron_expression": "30 2 * * *",  # Daily at 2:30 AM
        "next_run_at": datetime.now(UTC).replace(
            hour=2, minute=30, second=0, microsecond=0
        )
        + timedelta(days=1),
        "max_runtime_seconds": 300,
        "notify_on_failure": True,
    },
    # Cleanup stale agents - daily at 3 AM UTC
    {
        "job_key": "cleanup_stale_agents",
        "function_name": "cleanup_stale_agents",
        "display_name": "Cleanup Stale Agents",
        "description": "Remove agents that haven't reported in 30 days (cascades to checks and results)",
        "category": CATEGORY_CLEANUP,
        "enabled": False,  # Disabled by default - destructive operation
        "parameters": {"inactive_days": 30},
        "trigger_type": TRIGGER_CRON,
        "cron_expression": "0 3 * * *",  # Daily at 3 AM
        "next_run_at": None,  # Disabled, no next run
        "max_runtime_seconds": 300,
        "notify_on_failure": True,
    },
    # Cleanup old check artifacts - daily at 3:30 AM UTC
    {
        "job_key": "cleanup_check_artifacts",
        "function_name": "cleanup_check_artifacts",
        "display_name": "Cleanup Old Check Artifacts",
        "description": "Delete check artifacts (screenshots, logs) older than the Artifacts Retention setting",
        "category": CATEGORY_CLEANUP,
        "enabled": True,
        "trigger_type": TRIGGER_CRON,
        "cron_expression": "30 3 * * *",  # Daily at 3:30 AM
        "next_run_at": datetime.now(UTC).replace(
            hour=3, minute=30, second=0, microsecond=0
        )
        + timedelta(days=1),
        "max_runtime_seconds": 300,
        "notify_on_failure": True,
    },
    # Cleanup expired sessions - every 6 hours
    {
        "job_key": "cleanup_old_sessions",
        "function_name": "cleanup_old_sessions",
        "display_name": "Cleanup Expired Sessions",
        "description": "Delete expired user sessions older than 7 days",
        "category": CATEGORY_CLEANUP,
        "enabled": True,
        "parameters": {"days_to_keep": 7},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": 21600,  # Every 6 hours
        "next_run_at": datetime.now(UTC) + timedelta(hours=6),
        "max_runtime_seconds": 120,
        "notify_on_failure": True,
    },
    # ==========================================================================
    # DATABASE MAINTENANCE
    # ==========================================================================
    # Plain VACUUM and the aggregates' refresh, which lock nobody out. Its interval
    # follows SERVER__DATABASE_MAINTENANCE_INTERVAL_HOURS at every start
    # (`init_scheduler_defaults`).
    {
        "job_key": MAINTENANCE_JOB,
        "function_name": "run_database_maintenance",
        "display_name": "Database Maintenance",
        "description": "Vacuum the tables with many dead rows and refresh the hourly and daily aggregates; locks no table against reads or writes",
        "category": CATEGORY_SYSTEM,
        "enabled": True,
        "parameters": {},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": MAINTENANCE_INTERVAL_SECONDS,
        "next_run_at": datetime.now(UTC) + timedelta(hours=1),
        "max_runtime_seconds": 7200,
        "retry_limit": 0,  # Never auto-disable - tables bloat without it
        "notify_on_failure": True,
    },
    # VACUUM FULL, looking twice an hour so a window of one hour is never missed.
    {
        "job_key": "full_vacuum",
        "function_name": "run_full_vacuum",
        "display_name": "Full Vacuum (locks tables)",
        "description": "Rewrite the large tables that are mostly dead rows to give their space back to the disk. Each is locked whole while it is rewritten, so this runs only while the job is on and within the Full Vacuum hours in Settings",
        "category": CATEGORY_SYSTEM,
        "enabled": False,  # Off by default - it locks tables
        "parameters": {},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": 1800,
        "next_run_at": None,  # Disabled, no next run
        "max_runtime_seconds": 7200,
        # A table that takes longer than that is locked for nothing: tried once
        # more, half an hour later, and then the job is off.
        "retry_limit": 1,
        "backoff_seconds": 1800,
        "notify_on_failure": True,
    },
    # ==========================================================================
    # ALERTING JOBS
    # ==========================================================================
    # Heartbeats whose job did not call in time - every 60 seconds. A call that
    # never came is stored as a failed result, which its alerts then judge.
    {
        "job_key": "check_heartbeats",
        "function_name": "check_heartbeats",
        "display_name": "Check Heartbeats",
        "description": "Mark a heartbeat check down when its job has not called in on time",
        "category": CATEGORY_MONITORING,
        "enabled": True,
        "parameters": {},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": 60,
        "next_run_at": datetime.now(UTC) + timedelta(seconds=60),
        "max_runtime_seconds": 50,
        "retry_limit": 0,  # Never auto-disable - alerting is critical
        "notify_on_failure": True,
    },
    # Silence alerts (no_data, agent_offline) - every 60 seconds. They fire on
    # the absence of results, so no incoming result can evaluate them.
    {
        "job_key": "evaluate_silence_alerts",
        "function_name": "evaluate_silence_alerts",
        "display_name": "Evaluate Silence Alerts",
        "description": "Fire no-data and agent-offline alerts for checks and agents that stopped reporting",
        "category": CATEGORY_MONITORING,
        "enabled": True,
        "parameters": {},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": 60,
        "next_run_at": datetime.now(UTC) + timedelta(seconds=60),
        "max_runtime_seconds": 50,
        "retry_limit": 0,  # Never auto-disable - alerting is critical
        "notify_on_failure": True,
    },
    # ==========================================================================
    # MONITORING JOBS
    # ==========================================================================
    # Collect database metrics - every 5 minutes
    {
        "job_key": "collect_database_metrics",
        "function_name": "collect_database_metrics",
        "display_name": "Collect Database Metrics",
        "description": "Collect PostgreSQL/TimescaleDB health metrics for monitoring",
        "category": CATEGORY_MONITORING,
        "enabled": True,
        "parameters": {},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": 300,  # Every 5 minutes
        "next_run_at": datetime.now(UTC) + timedelta(minutes=5),
        "max_runtime_seconds": 60,
        "retry_limit": 0,  # Never auto-disable - monitoring is critical
        "notify_on_failure": True,
    },
    # Collect operational metrics - every 60 seconds (alerts, jobs, notifications, uptime)
    {
        "job_key": "collect_operational_metrics",
        "function_name": "collect_operational_metrics",
        "display_name": "Collect Operational Metrics",
        "description": "Refresh fast-changing Prometheus gauges (alerts, jobs, notifications, uptime)",
        "category": CATEGORY_MONITORING,
        "enabled": True,
        "parameters": {},
        "trigger_type": TRIGGER_INTERVAL,
        "interval_seconds": 60,
        "next_run_at": datetime.now(UTC) + timedelta(seconds=60),
        "max_runtime_seconds": 30,
        "retry_limit": 0,  # Never auto-disable - monitoring is critical
        "notify_on_failure": True,
    },
]
