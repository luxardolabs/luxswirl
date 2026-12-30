"""Insight tools: one call that answers a question, where the others read one thing.

Each wraps the call the matching /api/v1/admin/checks route makes, with the caller's
role, so a viewer reads every error as they do a check's results.
"""

from typing import Any

from mcp.types import TextContent, Tool

from app.mcp.authorization import require_tool_scope
from app.mcp.context import get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import body_schema, principal, without
from app.mcp.validators import (
    parse_body,
    validate_int_range,
    validate_optional_uuid,
    validate_uuid,
)
from app.models.enum_model import UptimeGroupBy
from app.schemas.failed_result_schema import FailedResultsQuery
from app.schemas.insight_schema import MAX_HOURS, MAX_OUTAGES
from app.schemas.outage_acknowledgement_schema import OutageAcknowledge
from app.schemas.recurring_outage_schema import RecurringOutagesQuery
from app.schemas.uptime_report_schema import UptimeReportQuery
from app.services.core.failed_result_core_service import FailedResultCoreService
from app.services.core.insight_core_service import InsightCoreService
from app.services.core.outage_acknowledgement_core_service import (
    OutageAcknowledgementCoreService,
)
from app.services.core.parent_suggestion_core_service import (
    ParentSuggestionCoreService,
)
from app.services.core.recurring_outage_core_service import RecurringOutageCoreService
from app.services.core.uptime_report_core_service import UptimeReportCoreService

TOOLS: list[Tool] = [
    Tool(
        name="what_happened",
        description=(
            "The outages of the last hours across every check, newest first: when each "
            "began, how long it lasted, whether it is over, ongoing or unknown (nothing "
            "has reported since), its error, who is on it (acknowledgement), and which "
            "notifications went out about it. "
            "held_by names the maintenance window that kept one from being sent, and "
            "held lists everything windows held. "
            "Use this for 'what happened overnight?'. other_notices are the "
            "notifications about anything else, a silent check or agent among them, "
            "and platform_problems what was wrong with LuxSwirl itself."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "hours": {
                    "type": "integer",
                    "description": f"How many hours back, 1-{MAX_HOURS}. Defaults to 24.",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        f"The most outages to list, 1-{MAX_OUTAGES}. Defaults to 50; "
                        "outage_count counts them all."
                    ),
                },
            },
        },
    ),
    Tool(
        name="suggest_check_parents",
        description=(
            "Which checks to have depend on their machine's ping check, so that a dead "
            "machine makes one notification: checks with no parent whose host is one an "
            "enabled ping check of the same agent pings. It changes nothing: "
            "set_check_dependents with a suggestion's parent_id and its whole "
            "dependent_ids applies it. parent_elsewhere lists the dependents whose "
            "parent pings another address than theirs, as when a service moved; "
            "parent_unsure those where one is a name and nothing says whether the two "
            "are one machine. No name is looked up (`compared`)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "Only this agent's checks. Defaults to every agent's.",
                }
            },
        },
    ),
    Tool(
        name="recurring_outages",
        description=(
            "The checks that fail on a schedule: the period, the times their outages "
            "begin ('every 12 h at 06:11 and 18:11') and how long one usually lasts. It "
            "points at a cron job, a backup or an automatic update. A schedule needs 4 "
            "repeats, and a few chance outages or a flapping check are not named, but "
            "for one that flaps in the same three hours or less of each day. Many other "
            "outages near its time hide a schedule. Times are by the clock of each "
            "check's time_zone. Use this for 'why does it keep failing?'."
        ),
        inputSchema=body_schema(RecurringOutagesQuery),
    ),
    Tool(
        name="search_failed_results",
        description=(
            "Failed results across every check, by what they say: error_contains, "
            "error_kind (tls_error, connection_refused, ...), error_type or http_status "
            "(503), over the last hours (168 is a week). For each check that has some: "
            "how many, the first, the last and the newest one's error. Filter the "
            "checks as list_checks does. Use this for 'what failed with a certificate "
            "error this week?'."
        ),
        inputSchema=body_schema(FailedResultsQuery),
    ),
    Tool(
        name="uptime_report",
        description=(
            "Uptime, outages, downtime and the 5 worst checks over 7, 30 or 90 days, "
            "for each tag, status page or check, the lowest uptime first: a monthly "
            "report in one call. prefix keeps the groups whose name starts so, and tag "
            "the checks with one tag. outages_known_since says how far back outages and "
            "downtime are counted, when that is less than the days asked for."
        ),
        inputSchema=body_schema(UptimeReportQuery),
    ),
    Tool(
        name="acknowledge_outage",
        description=(
            "Say that your user is on the outage a check is in now, so that everybody "
            "who reads it sees who and since when. It holds back no notification (that "
            "is snooze_alert_check) and does not carry over to the check's next "
            "outage. Whoever said so first stays."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "check_id": {"type": "string", "description": "Check UUID"},
                "started_at": {
                    "type": "string",
                    "description": "The outage's started_at, as what_happened gave it",
                },
            },
            "required": ["check_id", "started_at"],
        },
    ),
    Tool(
        name="withdraw_outage_acknowledgement",
        description=(
            "Say that nobody is on the outage a check is in now, whoever said that they "
            "were. Refused when that outage is over, or another has begun since."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "check_id": {"type": "string", "description": "Check UUID"},
                "started_at": {
                    "type": "string",
                    "description": "The outage's started_at, as what_happened gave it",
                },
            },
            "required": ["check_id", "started_at"],
        },
    ),
    Tool(
        name="fleet_health",
        description=(
            "What needs a look now, in one call: the checks that are down, flapping (3 "
            "or more outages in 6 hours), answering slower than usual (twice the past "
            "week's mean) or silent, the heartbeats whose call is late, and the agents that are offline, unapproved, on "
            "another version than the server, off the clock or losing reports. "
            "platform_problems is what is wrong with LuxSwirl itself, a notification "
            "provider that fails among it. healthy is true when there is none. Start "
            "here; alerting_health says whether anybody would be told."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="explain_alerts",
        description=(
            "Whether an outage of one check would be told, and to whom: each alert that "
            "covers it, what holds it back now (off, snoozed, a maintenance window, the "
            "check it depends on down, no provider, a rate limit), its providers, and how its last "
            "notification about the check went. not_covering says which alerts leave "
            "it out and why. Use this for 'why was nobody told?'."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "check_id": {"type": "string", "description": "Check UUID"},
            },
            "required": ["check_id"],
        },
    ),
]


async def handle_what_happened(arguments: dict[str, Any]) -> list[TextContent]:
    hours = validate_int_range(
        arguments.get("hours"), "hours", default=24, minimum=1, maximum=MAX_HOURS
    )
    limit = validate_int_range(
        arguments.get("limit"), "limit", default=50, minimum=1, maximum=MAX_OUTAGES
    )
    return json_response(
        await InsightCoreService.what_happened(
            get_db(),
            principal().user.role,
            hours,
            limit=limit,
            reads_agents=principal().may_read_agents,
        )
    )


async def handle_suggest_check_parents(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await ParentSuggestionCoreService.suggest(
            get_db(),
            agent_id=validate_optional_uuid(arguments.get("agent_id"), "agent_id"),
        )
    )


async def handle_recurring_outages(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await RecurringOutageCoreService.find(
            get_db(), parse_body(RecurringOutagesQuery, arguments)
        )
    )


async def handle_search_failed_results(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return json_response(
        await FailedResultCoreService.search(
            get_db(),
            principal().user.role,
            parse_body(FailedResultsQuery, arguments),
        )
    )


async def handle_uptime_report(arguments: dict[str, Any]) -> list[TextContent]:
    asked = parse_body(UptimeReportQuery, arguments)
    if asked.group_by == UptimeGroupBy.STATUS_PAGE:
        require_tool_scope(principal(), "uptime_report", "status_pages:read")
    return json_response(await UptimeReportCoreService.report(get_db(), asked))


async def handle_acknowledge_outage(arguments: dict[str, Any]) -> list[TextContent]:
    check_id = validate_uuid(arguments.get("check_id"), "check_id")
    data = parse_body(OutageAcknowledge, without(arguments, "check_id"))
    return json_response(
        await OutageAcknowledgementCoreService.acknowledge(
            get_db(), principal().user.username, check_id, data.started_at
        )
    )


async def handle_withdraw_outage_acknowledgement(
    arguments: dict[str, Any],
) -> list[TextContent]:
    check_id = validate_uuid(arguments.get("check_id"), "check_id")
    data = parse_body(OutageAcknowledge, without(arguments, "check_id"))
    await OutageAcknowledgementCoreService.withdraw(
        get_db(), principal().user.username, check_id, data.started_at
    )
    return json_response({"check_id": check_id, "acknowledgement": None})


async def handle_fleet_health(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await InsightCoreService.fleet_health(
            get_db(), reads_notifications=principal().may_read_notifications
        )
    )


async def handle_explain_alerts(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await InsightCoreService.explain_alerts(
            get_db(),
            principal().user.role,
            validate_uuid(arguments.get("check_id"), "check_id"),
        )
    )


HANDLERS = {
    "suggest_check_parents": handle_suggest_check_parents,
    "what_happened": handle_what_happened,
    "acknowledge_outage": handle_acknowledge_outage,
    "withdraw_outage_acknowledgement": handle_withdraw_outage_acknowledgement,
    "recurring_outages": handle_recurring_outages,
    "uptime_report": handle_uptime_report,
    "search_failed_results": handle_search_failed_results,
    "fleet_health": handle_fleet_health,
    "explain_alerts": handle_explain_alerts,
}
