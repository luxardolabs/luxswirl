"""
API v1 router aggregation.

Each surface of the JSON API has its own prefix and its own credential:
`/api/v1/agent` is the agent protocol (registration, key recovery, heartbeats,
the agent's own check list, result reports, job results and artifact uploads),
authenticated by the registration key or the agent's own key. `/api/v1/admin`
is the admin API, authenticated by a user's API token with that user's role.
`/api/v1/ping` takes the
calls of heartbeats' jobs, each authenticated by the token in its own address.
Nothing is mounted on `/api/v1` itself.
"""

from fastapi import APIRouter

from app.api.v1.routers import (
    admin_agent_router,
    admin_alert_router,
    admin_alerting_router,
    admin_check_result_router,
    admin_check_router,
    admin_check_run_router,
    admin_check_transfer_router,
    admin_heartbeat_activity_router,
    admin_heartbeat_group_router,
    admin_heartbeat_router,
    admin_identity_router,
    admin_insight_router,
    admin_job_router,
    admin_maintenance_job_router,
    admin_maintenance_window_router,
    admin_notification_log_router,
    admin_notification_provider_router,
    admin_outage_router,
    admin_platform_alert_router,
    admin_registration_key_router,
    admin_scheduler_router,
    admin_script_router,
    admin_secret_router,
    admin_setting_router,
    admin_status_page_router,
    admin_summary_report_router,
    admin_user_router,
    agent_router,
    artifact_router,
    check_router,
    check_run_router,
    job_router,
    ping_group_router,
    ping_router,
    result_router,
)

# The agent protocol: everything an agent calls.
agent_api_router = APIRouter(prefix="/agent")

agent_api_router.include_router(
    agent_router.agent_ops_router
)  # Register, heartbeat, key recovery
agent_api_router.include_router(check_router.router)  # The agent's own check list
agent_api_router.include_router(result_router.router)  # Result reports
agent_api_router.include_router(job_router.router)  # Job start and results
agent_api_router.include_router(artifact_router.router)  # Artifact uploads
agent_api_router.include_router(check_run_router.router)  # Runs someone asked for

# The admin API: everything an operator's token calls.
admin_api_router = APIRouter(prefix="/admin")

admin_api_router.include_router(admin_identity_router.router)  # Who am I, OpenAPI
admin_api_router.include_router(admin_agent_router.router)  # Agents
admin_api_router.include_router(admin_alert_router.router)  # Alert rules
admin_api_router.include_router(
    admin_platform_alert_router.router
)  # Alerts about LuxSwirl itself
admin_api_router.include_router(
    admin_alerting_router.router
)  # Whether anybody would be told
admin_api_router.include_router(
    admin_maintenance_window_router.router
)  # When alerts are held for planned work
admin_api_router.include_router(
    admin_summary_report_router.router
)  # The weekly and monthly reports by email
admin_api_router.include_router(
    admin_notification_provider_router.router
)  # Where alerts send
admin_api_router.include_router(
    admin_notification_log_router.router
)  # Every notification attempt
# Before the checks, whose `/checks/{check_id}` its fixed paths would fall into.
admin_api_router.include_router(admin_insight_router.router)
admin_api_router.include_router(admin_outage_router.router)  # Who is on an outage
admin_api_router.include_router(admin_check_run_router.router)  # Try one, run one now
admin_api_router.include_router(admin_check_router.router)  # Checks
admin_api_router.include_router(admin_heartbeat_router.router)  # Heartbeats
admin_api_router.include_router(
    admin_heartbeat_activity_router.router
)  # Their calls and runs
admin_api_router.include_router(
    admin_heartbeat_group_router.router
)  # One key for a group of jobs
admin_api_router.include_router(
    admin_check_transfer_router.router
)  # An agent's checks: export, import
admin_api_router.include_router(
    admin_check_result_router.router
)  # Check results, history, summary
admin_api_router.include_router(
    admin_registration_key_router.router
)  # Agent registration keys
admin_api_router.include_router(admin_status_page_router.router)  # Status pages
admin_api_router.include_router(admin_secret_router.router)  # Stored secrets
admin_api_router.include_router(admin_script_router.router)  # Shared scripts
admin_api_router.include_router(admin_setting_router.router)  # Settings
admin_api_router.include_router(admin_scheduler_router.router)  # Scheduled jobs
admin_api_router.include_router(admin_user_router.router)  # User accounts
admin_api_router.include_router(
    admin_job_router.router
)  # Agent jobs (network scan, discover)
admin_api_router.include_router(
    admin_maintenance_job_router.router
)  # Background job status

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(agent_api_router)
api_router.include_router(admin_api_router)
# Before the heartbeats' own addresses: a group's key in the path is told by its prefix,
# and `<key>/<name>` has the shape of `<token>/fail`.
api_router.include_router(ping_group_router.router)  # Jobs of a heartbeat group
api_router.include_router(ping_router.router)  # Heartbeats' jobs

__all__ = ["api_router"]
