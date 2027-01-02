"""Every function that opens a database session of its own, and why what it commits
needs no judging by what let a request in (`app/db/commit_conditions.py`).

A request's session is judged as it commits. One that a service opens beside it is not,
unless it is opened with `session_held_to`: so a function that opens one another way is
counted here, by what it is, before it can be merged.
"""

from __future__ import annotations

import ast
from pathlib import Path

import app
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(app.__file__).parent
OPENERS = {
    "worker_session",
    "get_session_maker",
    "AsyncSessionLocal",
    "get_engine",
    "one_off_connection",
    "one_off_session",
    "one_off_transaction",
}
# What runs with no request, or is the boundary itself.
NOT_A_REQUEST = ("background/", "db/", "scripts/", "main.py")

# Let a request in, or answer one already refused: before there is anything to hold to.
SIGN_IN = {
    "api/deps.py": {
        "_look_up_api_token",
        "require_agent_in_own_session",
        "require_group_key",
        "require_heartbeat_token",
    },
    "core/security.py": {"signed_out_meanwhile"},
    "mcp/server.py": {"_looked_up"},
    "web/deps.py": {"require_admin_in_own_session", "require_editor_in_own_session"},
}
# Leaves the condition with the session it opens, for the tool it then runs.
HOLDS_IT_ITSELF = {"mcp/server.py": {"_run"}}
# Records the call, whatever became of it.
AUDIT = {"api/audit_middleware.py": {"_audit"}, "mcp/server.py": {"_audit"}}
# A scheduler job, or a part of one: nobody's request, or one let start already.
JOBS = {
    "crud/database_maintenance_crud.py": {"_maintenance_connection"},
    "services/core/alive_call_core_service.py": {"call_when_due"},
    "services/core/check_run_core_service.py": {"cleanup_check_runs"},
    "services/core/cleanup_core_service.py": {
        "cleanup_check_artifacts",
        "cleanup_notification_logs",
        "cleanup_old_job_executions",
        "cleanup_old_sessions",
        "cleanup_stale_agents",
    },
    "services/core/database_maintenance_core_service.py": {
        "_full_vacuum_held",
        "_turn_full_vacuum_off",
        "measure_bloat",
        "rebuild_hourly_gaps",
        "refresh_aggregate",
        "run_cycle",
    },
    "services/core/heartbeat_core_service.py": {"check_heartbeats"},
    "services/core/monitoring_core_service.py": {
        "collect_database_metrics",
        "collect_operational_metrics",
    },
    "services/core/platform_watch_core_service.py": {"watch_platform"},
    "services/core/scheduler_core_service.py": {
        "_give_back",
        "_process_due_jobs",
        "_record",
        "_start_run",
    },
    "services/core/silence_alert_core_service.py": {"evaluate_silence_alerts"},
    "services/core/summary_report_send_core_service.py": {
        "_make_those_due",
        "_send_those_waiting",
    },
}
# Reads, and writes nothing. A held wait for a check run judges its reader at each look.
READS = {
    "services/core/check_run_core_service.py": {"wait_for"},
    "services/core/scheduler_core_service.py": {
        "get_all_jobs",
        "get_job",
        "get_job_history",
    },
}
# Hands an agent its runs, each judged by who asked for it, and the agent by its key, in
# the same transaction.
JUDGED_IN_CORE = {"services/core/check_run_core_service.py": {"claim"}}
# Sends something outside the database and notes when, and how it went: the note is true
# whoever asked, and changes nothing else.
NOTES_WHAT_WAS_SENT = {
    "services/core/alive_call_core_service.py": {"_call_and_note", "call_now"},
    "services/core/notification_core_service.py": {"test_provider"},
}
# The migration step, which no request reaches: as the database's superuser, or, to convert
# the tables of results, as the role that migrates.
MIGRATES = {
    "services/core/database_role_core_service.py": {
        "_as_superuser",
        "_require_same_database",
        "prepare",
    },
    "services/core/field_encryption_core_service.py": {
        "require_readable_before_preparing"
    },
    "services/core/hypertable_core_service.py": {
        "_try",
        "needs_a_start",
        "to_convert",
    },
    "services/core/timescale_update_core_service.py": {
        "bring_up_to_date",
        "run_failed_policies_soon",
    },
}
KINDS = (
    MIGRATES,
    SIGN_IN,
    HOLDS_IT_ITSELF,
    AUDIT,
    JOBS,
    READS,
    JUDGED_IN_CORE,
    NOTES_WHAT_WAS_SENT,
)


def _openers(tree: ast.Module) -> set[str]:
    """The innermost function around each call that opens a session."""
    found: set[str] = set()

    def walk(node: ast.AST, inside: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            inside = node.name
        if isinstance(node, ast.Call):
            called = node.func
            name = getattr(called, "id", getattr(called, "attr", None))
            if name in OPENERS:
                found.add(inside)
        for child in ast.iter_child_nodes(node):
            walk(child, inside)

    walk(tree, "<module>")
    return found


def test_every_session_opened_beside_a_request_is_held_to_it_or_counted() -> None:
    opened = {}
    for path in ROOT.rglob("*.py"):
        name = path.relative_to(ROOT).as_posix()
        if not name.startswith(NOT_A_REQUEST):
            functions = _openers(ast.parse(path.read_text()))
            if functions:
                opened[name] = functions

    counted: dict[str, set[str]] = {}
    for kind in KINDS:
        for name, functions in kind.items():
            counted.setdefault(name, set()).update(functions)
    assert opened == counted


def test_a_session_opened_another_way_is_seen() -> None:
    tree = ast.parse(
        "async def f():\n    async with worker_session() as db:\n        ...\n"
        "async def g():\n    async with session_held_to(let_in_by) as db:\n        ...\n"
    )

    assert _openers(tree) == {"f"}
