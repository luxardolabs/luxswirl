"""Job tools: agent jobs (network scan and discover) and background-job status.

Run a scan on an agent, read its result, and turn its hosts into checks: each wraps
the call the matching /api/v1/admin/jobs route makes.
"""

from typing import Any

from mcp.types import TextContent, Tool

from app.mcp.context import get_db
from app.mcp.formatting import json_response, text_response
from app.mcp.tools._base import (
    DESTRUCTIVE,
    PAGE_PROPERTIES,
    body_schema,
    bool_arg,
    choice,
    page_args,
    principal,
    text_arg,
)
from app.mcp.validators import (
    parse_body,
    validate_int_range,
    validate_optional_uuid,
    validate_uuid,
)
from app.models.enum_model import JobStatus, JobType
from app.schemas.admin_job_schema import AdminJobChecks, AdminJobCreate
from app.schemas.base_schema import MAX_TAG_LENGTH
from app.schemas.scan_coverage_schema import MAX_LISTED
from app.services.core.admin_job_core_service import AdminJobCoreService
from app.services.core.maintenance_job_core_service import MaintenanceJobCoreService
from app.services.core.scan_coverage_core_service import ScanCoverageCoreService

_JOB_ID = {"job_id": {"type": "string", "description": "Job UUID"}}

TOOLS: list[Tool] = [
    Tool(
        name="list_jobs",
        description=(
            "One page of agent jobs (network scans and discoveries), highest priority "
            "first, then newest. Each is a summary: `result_summary` has a scan's "
            "hosts_found and how many are in each category (a host with several "
            "services counts in each). The result itself is left out: read one with "
            "get_job, or pass include_result=true for every job of the page."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **PAGE_PROPERTIES,
                "status": {"type": "string", "enum": [s.value for s in JobStatus]},
                "job_type": {"type": "string", "enum": [t.value for t in JobType]},
                "agent_id": {"type": "string", "description": "Only this agent's jobs"},
                "tag": {
                    "type": "string",
                    "maxLength": MAX_TAG_LENGTH,
                    "description": "Only jobs with this tag",
                },
                "include_result": {
                    "type": "boolean",
                    "description": (
                        "Also return each job's whole result: a scan of a large "
                        "network is long. Defaults to false."
                    ),
                },
            },
        },
    ),
    Tool(
        name="get_job",
        description=(
            "One agent job, with its result once it has finished. A scan lists each "
            "host once under discovered_hosts, with its open_ports and the categories "
            "(web, ssh, database, other) they put it in; category_counts counts them. "
            "Its services name what is known by its port: Proxmox VE, Proxmox Backup "
            "Server, InfluxDB, MQTT, DNS, Home Assistant."
        ),
        inputSchema={"type": "object", "properties": _JOB_ID, "required": ["job_id"]},
    ),
    Tool(
        name="get_scan_coverage",
        description=(
            "What a completed network_scan found that no check watches: the hosts no "
            "check of the scan's agent reaches, and the open ports none connects to. "
            "`near` names a check that may be on it and does not count, and why: it is "
            "disabled, it runs on another agent (where the same address can be another "
            "machine), or its target is a name that may be this host's. No name is "
            "looked up. create_checks_from_job, or create_check, makes what is missing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_JOB_ID,
                "limit": {
                    "type": "integer",
                    "description": (
                        f"The most hosts to list, 1-{MAX_LISTED}. Defaults to 100; the "
                        "counts are whole."
                    ),
                },
            },
            "required": ["job_id"],
        },
    ),
    Tool(
        name="list_job_types",
        description=(
            "Each job type: what it does, whether it needs an agent, and the JSON "
            "Schema of the params create_job takes for it."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="create_job",
        description=(
            "Queue a job on an agent: the same body as POST /api/v1/admin/jobs. The "
            "agent picks it up on its next heartbeat; poll get_job for the result."
        ),
        inputSchema=body_schema(AdminJobCreate),
    ),
    Tool(
        name="cancel_job",
        description=(
            "Cancel an agent job that has not finished; a finished one is refused. A "
            "job already running is stopped at its agent's next heartbeat. Returns "
            "the job."
        ),
        inputSchema={"type": "object", "properties": _JOB_ID, "required": ["job_id"]},
    ),
    Tool(
        name="delete_job",
        description=(
            "Delete an agent job and its result, for good. Checks made from it stay."
        ),
        inputSchema={"type": "object", "properties": _JOB_ID, "required": ["job_id"]},
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="create_checks_from_job",
        description=(
            "Make checks from a completed network_scan's hosts, on an agent: by "
            "`template`, everything in one call, or one `kind` (ping, web, ssh, "
            "database, dns, tcp). A template's rules say which category or ports get "
            "which check_type, tags and settings, the first rule that names a port "
            'taking it: {"rules": [{"category": "host"}, {"ports": [8006], '
            '"check_type": "http", "tags": ["proxmox"]}, {"category": "web"}, '
            '{"category": "ssh"}, {"category": "other"}]}. A DNS server (port 53) gets a '
            "dns check unless its rule names a check_type. Each check is named for its "
            "host's reverse DNS name and depends on the host's ping check. dry_run "
            "answers with the checks it would make, and makes none. "
            "Kind tcp makes a TCP check for every "
            "open port web, ssh and database do not cover, or for exactly the ports "
            "in `ports`; make dns first, and tcp passes a DNS server over. web asks "
            "Proxmox (8006, 8007) over https: set verify_ssl false for a certificate it "
            "made itself. `checks` is the same body as POST "
            "/api/v1/admin/jobs/{id}/checks. A host whose check exists is skipped, and one "
            "no check can be made for is refused and named, the others still made; "
            "a request that would make more than 10,000 checks makes none."
        ),
        inputSchema={
            "type": "object",
            "properties": {**_JOB_ID, "checks": body_schema(AdminJobChecks)},
            "required": ["job_id", "checks"],
        },
    ),
    Tool(
        name="get_maintenance_job",
        description=(
            "A background job's status and progress (a bulk change, an import, a "
            "delete), by the id a change returned."
        ),
        inputSchema={"type": "object", "properties": _JOB_ID, "required": ["job_id"]},
    ),
    Tool(
        name="cancel_maintenance_job",
        description=(
            "Cancel a background job while it is still queued: your own, or any "
            "job for an admin whose token grants checks:admin. A running or "
            "finished job is refused."
        ),
        inputSchema={"type": "object", "properties": _JOB_ID, "required": ["job_id"]},
    ),
]


async def handle_list_jobs(arguments: dict[str, Any]) -> list[TextContent]:
    page, per_page = page_args(arguments)
    return json_response(
        await AdminJobCoreService.list_job_summaries(
            get_db(),
            principal().user.role,
            page=page,
            per_page=per_page,
            status=choice(arguments.get("status"), JobStatus, "status"),
            job_type=choice(arguments.get("job_type"), JobType, "job_type"),
            agent_id=validate_optional_uuid(arguments.get("agent_id"), "agent_id"),
            tag=text_arg(arguments.get("tag"), "tag", max_length=MAX_TAG_LENGTH),
            include_result=bool_arg(
                arguments.get("include_result"), "include_result", default=False
            ),
        )
    )


async def handle_get_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminJobCoreService.get_job_one_listing(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("job_id"), "job_id"),
        )
    )


async def handle_get_scan_coverage(arguments: dict[str, Any]) -> list[TextContent]:
    limit = validate_int_range(
        arguments.get("limit"), "limit", default=100, minimum=1, maximum=MAX_LISTED
    )
    return json_response(
        await ScanCoverageCoreService.coverage(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("job_id"), "job_id"),
            limit=limit,
        )
    )


async def handle_list_job_types(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(AdminJobCoreService.job_types())


async def handle_create_job(arguments: dict[str, Any]) -> list[TextContent]:
    data = parse_body(AdminJobCreate, arguments)
    return json_response(
        await AdminJobCoreService.create_job(get_db(), principal().user.username, data)
    )


async def handle_cancel_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AdminJobCoreService.cancel_job(
            get_db(), validate_uuid(arguments.get("job_id"), "job_id")
        )
    )


async def handle_delete_job(arguments: dict[str, Any]) -> list[TextContent]:
    await AdminJobCoreService.delete_job(
        get_db(), validate_uuid(arguments.get("job_id"), "job_id")
    )
    return text_response("Job deleted")


async def handle_create_checks_from_job(arguments: dict[str, Any]) -> list[TextContent]:
    job_id = validate_uuid(arguments.get("job_id"), "job_id")
    data = parse_body(AdminJobChecks, arguments.get("checks") or {})
    made = await AdminJobCoreService.create_checks(get_db(), job_id, data)
    return json_response(made.model_dump(mode="json", exclude_unset=True))


async def handle_get_maintenance_job(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await MaintenanceJobCoreService.get_by_id(
            get_db(), validate_uuid(arguments.get("job_id"), "job_id")
        )
    )


async def handle_cancel_maintenance_job(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await MaintenanceJobCoreService.cancel(
            get_db(),
            validate_uuid(arguments.get("job_id"), "job_id"),
            principal().user.id,
            actor_is_admin=principal().actor_is_admin,
        )
    )


HANDLERS = {
    "list_jobs": handle_list_jobs,
    "get_job": handle_get_job,
    "get_scan_coverage": handle_get_scan_coverage,
    "list_job_types": handle_list_job_types,
    "create_job": handle_create_job,
    "cancel_job": handle_cancel_job,
    "delete_job": handle_delete_job,
    "create_checks_from_job": handle_create_checks_from_job,
    "get_maintenance_job": handle_get_maintenance_job,
    "cancel_maintenance_job": handle_cancel_maintenance_job,
}
