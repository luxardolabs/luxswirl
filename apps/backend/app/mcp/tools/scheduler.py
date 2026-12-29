"""Scheduler tools: list, read, history, turn on or off, run, reset.

An admin's alone. Each wraps the call the matching /api/v1/admin/scheduler/jobs
route makes. The argument is `job`, not `job_key`: the audit log hides whatever sits
under a name that reads as a secret's, and it must say which job was run or turned off.
"""

from typing import Any

from mcp.types import TextContent, Tool

from app.db import conditions_of
from app.mcp.context import get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import required_text
from app.mcp.validators import validate_int_range
from app.services.core.admin_scheduler_core_service import AdminSchedulerCoreService

# The longest job key stored.
_KEY_LENGTH = 191
_JOB = {
    "job": {
        "type": "string",
        "maxLength": _KEY_LENGTH,
        "description": (
            "The job's `job_key` as list_scheduler_jobs gives it, e.g. "
            "cleanup_old_sessions"
        ),
    }
}
# The history page, as on the admin API.
_MAX_RUNS = 200


def _tool(name: str, description: str) -> Tool:
    """A tool that takes one job."""
    return Tool(
        name=name,
        description=description,
        inputSchema={"type": "object", "properties": _JOB, "required": ["job"]},
    )


TOOLS: list[Tool] = [
    Tool(
        name="list_scheduler_jobs",
        description=(
            "The server's own scheduled upkeep (cleanups, metrics collection, silence "
            "alerts): each job's schedule, state and run counts. These are not the "
            "jobs agents run, which list_jobs shows."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    _tool(
        "get_scheduler_job", "One scheduled job: its schedule, state and run counts."
    ),
    Tool(
        name="get_scheduler_job_history",
        description=(
            "A scheduled job's newest runs, newest first: when, how long, the outcome "
            "and any error."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_JOB,
                "limit": {
                    "type": "integer",
                    "description": f"How many runs, 1-{_MAX_RUNS}. Defaults to 50.",
                },
            },
            "required": ["job"],
        },
    ),
    _tool("enable_scheduler_job", "Turn a scheduled job on, scheduled from now."),
    _tool(
        "disable_scheduler_job",
        (
            "Turn a scheduled job off: it runs again only when turned on or run by "
            "hand. With a cleanup off, what it cleans up grows; with "
            "evaluate_silence_alerts off, silent checks alert no one."
        ),
    ),
    _tool(
        "run_scheduler_job",
        (
            "Run a scheduled job now and answer when it ends. A run that failed is "
            "answered with `status` failed and its `error`; a job already running is "
            "refused."
        ),
    ),
    _tool(
        "reset_scheduler_job",
        "Clear a scheduled job's retry and failure counts, and turn it on.",
    ),
]


def _job(arguments: dict[str, Any]) -> str:
    return required_text(arguments.get("job"), "job", max_length=_KEY_LENGTH)


async def handle_list_scheduler_jobs(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(await AdminSchedulerCoreService.list_jobs())


async def handle_get_scheduler_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(await AdminSchedulerCoreService.get_job(_job(arguments)))


async def handle_get_scheduler_job_history(
    arguments: dict[str, Any],
) -> list[TextContent]:
    limit = validate_int_range(
        arguments.get("limit"), "limit", default=50, minimum=1, maximum=_MAX_RUNS
    )
    return json_response(
        await AdminSchedulerCoreService.get_history(_job(arguments), limit)
    )


async def handle_enable_scheduler_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminSchedulerCoreService.set_enabled(get_db(), _job(arguments), True)
    )


async def handle_disable_scheduler_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminSchedulerCoreService.set_enabled(get_db(), _job(arguments), False)
    )


async def handle_run_scheduler_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminSchedulerCoreService.run_job(
            _job(arguments), let_in_by=conditions_of(get_db())
        )
    )


async def handle_reset_scheduler_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminSchedulerCoreService.reset_job(get_db(), _job(arguments))
    )


HANDLERS = {
    "list_scheduler_jobs": handle_list_scheduler_jobs,
    "get_scheduler_job": handle_get_scheduler_job,
    "get_scheduler_job_history": handle_get_scheduler_job_history,
    "enable_scheduler_job": handle_enable_scheduler_job,
    "disable_scheduler_job": handle_disable_scheduler_job,
    "run_scheduler_job": handle_run_scheduler_job,
    "reset_scheduler_job": handle_reset_scheduler_job,
}
