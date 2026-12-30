"""Summary report tools: list, read, make, change, delete, preview and send the weekly
and monthly reports by email.

Each wraps the call the matching /api/v1/admin/summary-reports route makes.
"""

from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.mcp.context import get_db
from app.mcp.formatting import json_response, text_response
from app.mcp.tools._base import DESTRUCTIVE, body_schema, principal
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import parse_body, validate_uuid
from app.schemas.summary_report_schema import SummaryReportCreate, SummaryReportUpdate
from app.services.core.summary_report_core_service import SummaryReportCoreService
from app.services.core.summary_report_send_core_service import (
    SummaryReportSendCoreService,
)

_REPORT_ID = {"report_id": {"type": "string", "description": "Summary report UUID"}}
_BY_ID = {"type": "object", "properties": _REPORT_ID, "required": ["report_id"]}

TOOLS: list[Tool] = [
    Tool(
        name="list_summary_reports",
        description=(
            "Every weekly or monthly report by email: what each is about, when it is "
            "next due, how the last one went (last_send), and in trouble what keeps it "
            "from arriving."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="get_summary_report",
        description="One summary report as it is set up, and how the last one went.",
        inputSchema=_BY_ID,
    ),
    Tool(
        name="preview_summary_report",
        description=(
            "What a summary report would say now, as its mail's subject and text: what "
            "needs a look, then each check and job with its state, uptime, outages and "
            "time down, the worst first. Nothing is sent. It may take up to a minute."
        ),
        inputSchema=_BY_ID,
    ),
    Tool(
        name="get_last_summary_report",
        description=(
            "The last report made, by itself or by hand: its subject and text, and "
            "whether it arrived."
        ),
        inputSchema=_BY_ID,
    ),
    Tool(
        name="create_summary_report",
        description=(
            "Make a report that goes out by email each week or month: how every check "
            "and job stands, and its uptime, outages and time down over that time and "
            "the time before. It is about every check, those with one of tags, or those "
            "on status_page_id. notification_provider_id is an email provider "
            "(list_notification_providers), whose recipients get it. It is off unless "
            "is_enabled is true: preview it, send it once with send_summary_report, "
            "then switch it on with update_summary_report."
        ),
        inputSchema=body_schema(SummaryReportCreate),
    ),
    Tool(
        name="update_summary_report",
        description=(
            "Change a summary report, or switch it on or off with is_enabled: a field "
            "left out of `changes` is unchanged. To go from tags to a status page send "
            "tags [] with status_page_id, and the other way status_page_id null."
        ),
        inputSchema=changes_schema(_REPORT_ID, SummaryReportUpdate),
    ),
    Tool(
        name="send_summary_report",
        description=(
            "Make a summary report now and send it to its provider's recipients within "
            "a minute, whether it is on or off. The one that is due comes all the same. "
            "Then get_last_summary_report says whether it arrived."
        ),
        inputSchema=_BY_ID,
    ),
    Tool(
        name="delete_summary_report",
        description="Delete a summary report, with the ones made of it.",
        inputSchema=_BY_ID,
        annotations=DESTRUCTIVE,
    ),
]

# The same words twice over: an assistant reads the text.
_AS_TEXT = {"html", "content"}


def _report_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("report_id"), "report_id")


async def handle_list_summary_reports(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(await SummaryReportCoreService.list_reports(get_db()))


async def handle_get_summary_report(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await SummaryReportCoreService.get_report(get_db(), _report_id(arguments))
    )


async def handle_preview_summary_report(
    arguments: dict[str, Any],
) -> list[TextContent]:
    report = await SummaryReportSendCoreService.preview(get_db(), _report_id(arguments))
    return json_response(report.model_dump(mode="json", exclude=_AS_TEXT))


async def handle_get_last_summary_report(
    arguments: dict[str, Any],
) -> list[TextContent]:
    last = await SummaryReportSendCoreService.last(get_db(), _report_id(arguments))
    return json_response(
        {
            "send": last.send.model_dump(mode="json"),
            "report": last.report.model_dump(mode="json", exclude=_AS_TEXT),
        }
    )


async def handle_create_summary_report(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await SummaryReportCoreService.create_report(
            get_db(),
            parse_body(SummaryReportCreate, arguments),
            principal().user.username,
        )
    )


async def handle_update_summary_report(
    arguments: dict[str, Any],
) -> list[TextContent]:
    report_id = _report_id(arguments)
    return json_response(
        await SummaryReportCoreService.update_report(
            get_db(),
            report_id,
            changes_arg(SummaryReportUpdate, arguments),
            principal().user.username,
        )
    )


async def handle_send_summary_report(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await SummaryReportSendCoreService.send_now(
            get_db(), _report_id(arguments), principal().user.username
        )
    )


async def handle_delete_summary_report(
    arguments: dict[str, Any],
) -> list[TextContent]:
    await SummaryReportCoreService.delete_report(
        get_db(), _report_id(arguments), principal().user.username
    )
    return text_response("Summary report deleted")


HANDLERS = {
    "list_summary_reports": handle_list_summary_reports,
    "get_summary_report": handle_get_summary_report,
    "preview_summary_report": handle_preview_summary_report,
    "get_last_summary_report": handle_get_last_summary_report,
    "create_summary_report": handle_create_summary_report,
    "update_summary_report": handle_update_summary_report,
    "send_summary_report": handle_send_summary_report,
    "delete_summary_report": handle_delete_summary_report,
}
