"""Authorization registry: every MCP tool mapped to the scopes and role it needs.

Port of LuxPM's (and LuxWX's) `registry.py`. This is the single source of truth for
the MCP security model. **A tool with no registry entry is DENIED, not allowed**, and
a tool exposed without an entry fails `tests/mcp_server/test_mcp_authorization.py`.

Each entry mirrors the admin-API route the tool stands for:
- `scopes`: every concrete `family:action` the call needs (app/core/authorization).
  A tool that reaches a second family names both, as the route does.
- `role`: the lowest user role the route takes (ApiUser / ApiEditor / ApiAdmin).

LuxPM's and LuxWX's resource resolvers (project, station) have no counterpart:
LuxSwirl has one organisation, so the token's user and role are the whole boundary.
"""

from dataclasses import dataclass

from app.models.enum_model import UserRole


@dataclass(frozen=True)
class ToolGate:
    """Authorization requirements for a single MCP tool."""

    scopes: tuple[str, ...]
    role: UserRole = UserRole.VIEWER


_EDITOR = UserRole.EDITOR
_ADMIN = UserRole.ADMIN

# ----------------------------------------------------------------------
# The registry. Grouped by family; alphabetical within each group.
# ----------------------------------------------------------------------

REGISTRY: dict[str, ToolGate] = {
    # --- Agents -------------------------------------------------------------
    "approve_agent": ToolGate(("agents:write",), _EDITOR),
    "archive_agent": ToolGate(("agents:write",), _EDITOR),
    # An agent key reads every one of the agent's checks, credentials included.
    "create_agent_key": ToolGate(
        ("agents:write", "agents:admin", "checks:admin"), _EDITOR
    ),
    # The agent's checks are deleted with it.
    "delete_agent": ToolGate(("agents:write", "checks:write"), _EDITOR),
    "disable_agent": ToolGate(("agents:write",), _EDITOR),
    "enable_agent": ToolGate(("agents:write",), _EDITOR),
    "force_reload_agent": ToolGate(("agents:write",), _EDITOR),
    "get_agent": ToolGate(("agents:read",)),
    "get_agent_install": ToolGate(("agents:read",)),
    "get_agent_runs": ToolGate(("agents:read",)),
    "list_agents": ToolGate(("agents:read",)),
    "pause_agent": ToolGate(("agents:write",), _EDITOR),
    "regenerate_agent_key": ToolGate(
        ("agents:write", "agents:admin", "checks:admin"), _EDITOR
    ),
    "reject_agent": ToolGate(("agents:write",), _EDITOR),
    "restore_agent": ToolGate(("agents:write",), _EDITOR),
    "resume_agent": ToolGate(("agents:write",), _EDITOR),
    "revoke_agent_key": ToolGate(("agents:write",), _EDITOR),
    "update_agent": ToolGate(("agents:write",), _EDITOR),
    # --- Alerts -------------------------------------------------------------
    "create_alert": ToolGate(("alerts:write",), _EDITOR),
    "delete_alert": ToolGate(("alerts:write",), _EDITOR),
    "disable_alert": ToolGate(("alerts:write",), _EDITOR),
    "enable_alert": ToolGate(("alerts:write",), _EDITOR),
    "get_alert": ToolGate(("alerts:read",)),
    "list_alerts": ToolGate(("alerts:read",)),
    "set_alert_checks": ToolGate(("alerts:write",), _EDITOR),
    "set_alert_providers": ToolGate(("alerts:write",), _EDITOR),
    # Snoozing is any user's, as on the web and the admin API.
    "snooze_alert_check": ToolGate(("alerts:write",)),
    "unsnooze_alert_check": ToolGate(("alerts:write",)),
    "update_alert": ToolGate(("alerts:write",), _EDITOR),
    # --- Alerting itself -----------------------------------------------------
    "accept_alerting_finding": ToolGate(("alerts:write", "checks:read"), _EDITOR),
    "add_starter_alerts": ToolGate(("alerts:write",), _EDITOR),
    "alerting_health": ToolGate(
        ("alerts:read", "checks:read", "agents:read", "notifications:read")
    ),
    "call_outside_watch": ToolGate(("alerts:admin",), _ADMIN),
    "create_platform_alert": ToolGate(("alerts:write",), _EDITOR),
    "delete_outside_watch": ToolGate(("alerts:admin",), _ADMIN),
    "delete_platform_alert": ToolGate(("alerts:write",), _EDITOR),
    "get_platform_alert": ToolGate(("alerts:read",)),
    "list_platform_alerts": ToolGate(("alerts:read",)),
    "set_outside_watch": ToolGate(("alerts:admin",), _ADMIN),
    "snooze_platform_problem": ToolGate(("alerts:write",), _EDITOR),
    "take_back_alerting_finding": ToolGate(("alerts:write",), _EDITOR),
    "unsnooze_platform_problem": ToolGate(("alerts:write",), _EDITOR),
    "update_platform_alert": ToolGate(("alerts:write",), _EDITOR),
    # --- Maintenance windows (they hold alerts' notifications) ----------------
    "create_maintenance_window": ToolGate(("alerts:write",), _EDITOR),
    "delete_maintenance_window": ToolGate(("alerts:write",), _EDITOR),
    "end_maintenance_window": ToolGate(("alerts:write",), _EDITOR),
    "get_maintenance_window": ToolGate(("alerts:read",)),
    "list_maintenance_windows": ToolGate(("alerts:read",)),
    "update_maintenance_window": ToolGate(("alerts:write",), _EDITOR),
    # --- Summary reports (sent by email through a notification provider) ------
    "create_summary_report": ToolGate(("alerts:write",), _EDITOR),
    "delete_summary_report": ToolGate(("alerts:write",), _EDITOR),
    # What one says names every check it is about.
    "get_last_summary_report": ToolGate(("alerts:read", "checks:read")),
    "get_summary_report": ToolGate(("alerts:read",)),
    "list_summary_reports": ToolGate(("alerts:read",)),
    "preview_summary_report": ToolGate(("alerts:read", "checks:read")),
    "send_summary_report": ToolGate(("alerts:write",), _EDITOR),
    "update_summary_report": ToolGate(("alerts:write",), _EDITOR),
    # --- Checks -------------------------------------------------------------
    # bulk_create_checks needs alerts:write too when it assigns alerts, which its
    # handler judges from the arguments, as the route does.
    "bulk_create_checks": ToolGate(("checks:write",), _EDITOR),
    "bulk_delete_checks": ToolGate(("checks:write",), _EDITOR),
    "bulk_disable_checks": ToolGate(("checks:write",), _EDITOR),
    "bulk_enable_checks": ToolGate(("checks:write",), _EDITOR),
    "bulk_update_checks": ToolGate(("checks:write",), _EDITOR),
    "clone_check": ToolGate(("checks:write",), _EDITOR),
    "count_checks": ToolGate(("checks:read",)),
    "create_check": ToolGate(("checks:write",), _EDITOR),
    "delete_check": ToolGate(("checks:write",), _EDITOR),
    "disable_check": ToolGate(("checks:write",), _EDITOR),
    "enable_check": ToolGate(("checks:write",), _EDITOR),
    # An export carries every credential, and an import may replace any check.
    "export_checks": ToolGate(("checks:read",), _ADMIN),
    "get_check": ToolGate(("checks:read",)),
    # A screenshot or trace records what a check's browser saw, login forms included.
    "get_check_artifact": ToolGate(("checks:read",), _EDITOR),
    "get_check_history": ToolGate(("checks:read",)),
    "get_check_result": ToolGate(("checks:read",)),
    "get_check_results": ToolGate(("checks:read",)),
    # A run is read by who asked for it, whole, as an editor reads results.
    "get_check_run": ToolGate(("checks:read",), _EDITOR),
    "get_check_summary": ToolGate(("checks:read",)),
    "import_checks": ToolGate(("checks:admin",), _ADMIN),
    "list_check_dependents": ToolGate(("checks:read",)),
    "list_checks": ToolGate(("checks:read",)),
    "run_check_now": ToolGate(("checks:write",), _EDITOR),
    "set_check_dependents": ToolGate(("checks:write",), _EDITOR),
    "test_check": ToolGate(("checks:write",), _EDITOR),
    "update_check": ToolGate(("checks:write",), _EDITOR),
    # --- Heartbeats (checks a job calls) -------------------------------------
    "create_heartbeat": ToolGate(("checks:write",), _EDITOR),
    "delete_heartbeat": ToolGate(("checks:write",), _EDITOR),
    "export_heartbeat": ToolGate(("checks:read",)),
    "get_heartbeat": ToolGate(("checks:read",)),
    "get_heartbeat_call": ToolGate(("checks:read",)),
    "list_heartbeat_calls": ToolGate(("checks:read",)),
    "list_heartbeat_runs": ToolGate(("checks:read",)),
    "list_heartbeats": ToolGate(("checks:read",)),
    "preview_heartbeat_schedule": ToolGate(("checks:read",)),
    "replace_heartbeat_address": ToolGate(("checks:write",), _EDITOR),
    "update_heartbeat": ToolGate(("checks:write",), _EDITOR),
    # --- Heartbeat groups (one key for the jobs of many machines) ------------
    "create_heartbeat_group": ToolGate(("checks:write",), _EDITOR),
    "delete_heartbeat_group": ToolGate(("checks:write",), _EDITOR),
    "get_heartbeat_group": ToolGate(("checks:read",)),
    "list_heartbeat_groups": ToolGate(("checks:read",)),
    "replace_heartbeat_group_key": ToolGate(("checks:write",), _EDITOR),
    "revoke_heartbeat_group_key": ToolGate(("checks:write",), _EDITOR),
    "update_heartbeat_group": ToolGate(("checks:write",), _EDITOR),
    # --- Insights (each reads across families, and needs every one it reads) --
    # Saying that somebody is on an outage is any user's, as a snooze is.
    "acknowledge_outage": ToolGate(("checks:read", "alerts:write")),
    "explain_alerts": ToolGate(("checks:read", "alerts:read", "notifications:read")),
    "fleet_health": ToolGate(("checks:read", "agents:read")),
    "recurring_outages": ToolGate(("checks:read",)),
    "search_failed_results": ToolGate(("checks:read",)),
    "suggest_check_parents": ToolGate(("checks:read", "jobs:read")),
    "withdraw_outage_acknowledgement": ToolGate(("checks:read", "alerts:write")),
    # By status page it needs status_pages:read too, which its handler judges.
    "uptime_report": ToolGate(("checks:read",)),
    "what_happened": ToolGate(("checks:read", "notifications:read")),
    # --- Jobs ---------------------------------------------------------------
    "cancel_job": ToolGate(("jobs:write",), _EDITOR),
    "cancel_maintenance_job": ToolGate(("jobs:write",), _EDITOR),
    "create_checks_from_job": ToolGate(("jobs:write", "checks:write"), _EDITOR),
    "create_job": ToolGate(("jobs:write",), _EDITOR),
    "delete_job": ToolGate(("jobs:write",), _EDITOR),
    "get_job": ToolGate(("jobs:read",)),
    "get_scan_coverage": ToolGate(("jobs:read", "checks:read")),
    "get_maintenance_job": ToolGate(("jobs:read",)),
    "list_job_types": ToolGate(("jobs:read",)),
    "list_jobs": ToolGate(("jobs:read",)),
    # --- Notifications ------------------------------------------------------
    "create_notification_provider": ToolGate(("notifications:write",), _EDITOR),
    "delete_notification_provider": ToolGate(("notifications:write",), _EDITOR),
    "disable_notification_provider": ToolGate(("notifications:write",), _EDITOR),
    "enable_notification_provider": ToolGate(("notifications:write",), _EDITOR),
    "get_notification_provider": ToolGate(("notifications:read",)),
    "list_notification_logs": ToolGate(("notifications:read",)),
    "list_notification_provider_types": ToolGate(("notifications:read",)),
    "list_notification_providers": ToolGate(("notifications:read",)),
    "test_notification_provider": ToolGate(("notifications:write",), _EDITOR),
    "update_notification_provider": ToolGate(("notifications:write",), _EDITOR),
    # --- Status pages -------------------------------------------------------
    "create_status_page": ToolGate(("status_pages:write",), _EDITOR),
    "delete_status_page": ToolGate(("status_pages:write",), _EDITOR),
    "get_status_page": ToolGate(("status_pages:read",)),
    "list_status_pages": ToolGate(("status_pages:read",)),
    "set_status_page_items": ToolGate(("status_pages:write",), _EDITOR),
    "update_status_page": ToolGate(("status_pages:write",), _EDITOR),
    # --- Registration keys (an admin's; every change needs the admin action) -
    "create_registration_key": ToolGate(("registration_keys:admin",), _ADMIN),
    "get_registration_key": ToolGate(("registration_keys:read",), _ADMIN),
    "list_registration_keys": ToolGate(("registration_keys:read",), _ADMIN),
    "revoke_registration_key": ToolGate(("registration_keys:admin",), _ADMIN),
    # --- Scheduler (an admin's; every change needs the admin action) ---------
    "disable_scheduler_job": ToolGate(("scheduler:admin",), _ADMIN),
    "enable_scheduler_job": ToolGate(("scheduler:admin",), _ADMIN),
    "get_scheduler_job": ToolGate(("scheduler:read",), _ADMIN),
    "get_scheduler_job_history": ToolGate(("scheduler:read",), _ADMIN),
    "list_scheduler_jobs": ToolGate(("scheduler:read",), _ADMIN),
    "reset_scheduler_job": ToolGate(("scheduler:admin",), _ADMIN),
    "run_scheduler_job": ToolGate(("scheduler:admin",), _ADMIN),
    # --- Secrets (an editor lists them, to refer to one) ---------------------
    "create_secret": ToolGate(("secrets:admin",), _ADMIN),
    "delete_secret": ToolGate(("secrets:admin",), _ADMIN),
    "get_secret": ToolGate(("secrets:read",), _EDITOR),
    "list_secrets": ToolGate(("secrets:read",), _EDITOR),
    "update_secret": ToolGate(("secrets:admin",), _ADMIN),
    # --- Shared scripts (code on every agent their checks run on) ------------
    "create_script": ToolGate(("checks:admin",), _ADMIN),
    "delete_script": ToolGate(("checks:admin",), _ADMIN),
    "get_script": ToolGate(("checks:read",), _EDITOR),
    "list_scripts": ToolGate(("checks:read",), _EDITOR),
    "update_script": ToolGate(("checks:admin",), _ADMIN),
    # --- Settings (an admin's; every change needs the admin action) ----------
    "create_metrics_token": ToolGate(("settings:admin",), _ADMIN),
    "get_setting": ToolGate(("settings:read",), _ADMIN),
    "list_settings": ToolGate(("settings:read",), _ADMIN),
    "reset_setting": ToolGate(("settings:admin",), _ADMIN),
    "set_setting": ToolGate(("settings:admin",), _ADMIN),
    # --- Users (an admin's; every change needs the admin action) -------------
    "create_user": ToolGate(("users:admin",), _ADMIN),
    "delete_user": ToolGate(("users:admin",), _ADMIN),
    "get_user": ToolGate(("users:read",), _ADMIN),
    "list_users": ToolGate(("users:read",), _ADMIN),
    "reset_user_password": ToolGate(("users:admin",), _ADMIN),
    "unlock_user": ToolGate(("users:admin",), _ADMIN),
    "update_user": ToolGate(("users:admin",), _ADMIN),
}


# What a client lists for its person: each prompt and resource with every tool it needs.
# One is offered, and answered, to a token that may call all of them, so neither opens
# anything a tool call does not. One with no entry here is denied.
PROMPT_TOOLS: dict[str, tuple[str, ...]] = {
    "morning_report": ("what_happened", "fleet_health", "alerting_health"),
    "set_up_email_alerts": (
        "alerting_health",
        "list_notification_provider_types",
        "list_notification_providers",
        "create_notification_provider",
        "test_notification_provider",
        "list_alerts",
        "add_starter_alerts",
        "set_alert_providers",
    ),
    "triage_outage": (
        "fleet_health",
        "what_happened",
        "explain_alerts",
        "list_checks",
    ),
    "why_was_nobody_told": (
        "what_happened",
        "explain_alerts",
        "list_notification_logs",
        "alerting_health",
        "list_checks",
    ),
}
RESOURCE_TOOLS: dict[str, tuple[str, ...]] = {
    "check": ("get_check",),
    "fleet_health": ("fleet_health",),
    "status_page": ("get_status_page",),
}


def get_gate(tool_name: str) -> ToolGate | None:
    """Return the gate for a tool, or None if unregistered (which the gate treats as DENY)."""
    return REGISTRY.get(tool_name)


# Tools that bypass scope + role checks: introspection about the TOKEN ITSELF, not
# about any monitoring data. Available to any authenticated token.
META_TOOLS: frozenset[str] = frozenset({"whoami"})


def is_meta_tool(tool_name: str) -> bool:
    return tool_name in META_TOOLS


def registered_tools() -> frozenset[str]:
    """Every tool name known to the registry."""
    return frozenset(REGISTRY.keys())
