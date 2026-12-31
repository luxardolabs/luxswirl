"""Alerting tools: whether alerting works, the alerts about LuxSwirl itself, those an
install lacks, and the address outside that is told the server is alive.

Each wraps the call the matching /api/v1/admin/alerting or /platform-alerts route makes.
"""

from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.core.exceptions import ValidationException
from app.mcp.context import get_db
from app.mcp.formatting import json_response, text_response
from app.mcp.tools._base import DESTRUCTIVE, body_schema, principal
from app.mcp.tools._changes import changes_arg, changes_schema
from app.mcp.validators import parse_body, validate_int_range, validate_uuid
from app.models.enum_model import AlertingFinding
from app.schemas.alerting_health_schema import (
    FindingAccept,
    SnoozeProblem,
    StarterAlertsCreate,
)
from app.schemas.outside_watch_schema import OutsideWatchUpdate
from app.schemas.platform_alert_schema import PlatformAlertCreate, PlatformAlertUpdate
from app.services.core.alerting_choice_core_service import AlertingChoiceCoreService
from app.services.core.alerting_health_core_service import AlertingHealthCoreService
from app.services.core.alive_call_core_service import AliveCallCoreService
from app.services.core.platform_alert_core_service import PlatformAlertCoreService

_ALERT_ID = {"alert_id": {"type": "string", "description": "Platform alert UUID"}}
_BY_ID = {"type": "object", "properties": _ALERT_ID, "required": ["alert_id"]}
_PROBLEM_ID = {
    "problem_id": {
        "type": "string",
        "description": "The problem's id, from alerting_health or fleet_health",
    }
}
_FINDING = {
    "finding": {
        "type": "string",
        "enum": [finding.value for finding in AlertingFinding],
        "description": "The finding, from alerting_health",
    }
}
_NOTHING: dict[str, Any] = {"type": "object", "properties": {}}

TOOLS: list[Tool] = [
    Tool(
        name="alerting_health",
        description=(
            "Whether anybody would be told of an outage, in one call: needs_a_look says "
            "in words what stands in the way (a provider whose sends fail, an alert "
            "with no provider, checks no alert covers, an agent near its limits, a job "
            "that fails), and in_order is true when nothing does. missing_alerts names "
            "the kinds of alert there is none of: add_starter_alerts makes them. "
            "left_out are checks an alert leaves out by its own exclude_tags, on "
            "purpose, and no finding; can_be_accepted names what may be a choice too, "
            "for accept_alerting_finding; accepted is what somebody accepted. "
            "watching_agents are the agents that tell their owner themselves when this "
            "server is down or cannot send alerts, and how their last message went. Use "
            "this after setting alerting up, and for 'would I be told?'."
        ),
        inputSchema=_NOTHING,
    ),
    Tool(
        name="add_starter_alerts",
        description=(
            "Make the alerts an install should have and has none of, each sent through "
            "the providers named: check_down (any check, 3 failures in a row), "
            "agent_offline, no_data (a silent check), certificate (30, 14, 7 and 1 "
            "days) and platform_health (LuxSwirl itself). A kind there is an alert of "
            "already is passed over, so calling it twice is safe, and one accepted as "
            "missing is made only when `alerts` names it. The quickest way to "
            "be told when anything goes wrong. Ask the person before making them."
        ),
        inputSchema=body_schema(StarterAlertsCreate),
    ),
    Tool(
        name="accept_alerting_finding",
        description=(
            "Leave one finding of alerting_health's can_be_accepted as it is, because "
            "the person chose it: there is no alert of a kind, or some checks are "
            "covered by none. in_order is then true without it, and it is shown as "
            "accepted, with who and when. It comes back when it gets worse: another "
            "check uncovered, or an alert made and deleted again. uncovered_checks "
            "needs expected_count, its `checks`. What is broken cannot be accepted. "
            "Ask the person first: nobody is told of what they accept."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_FINDING,
                **body_schema(FindingAccept)["properties"],
            },
            "required": ["finding"],
        },
    ),
    Tool(
        name="take_back_alerting_finding",
        description="Show an accepted finding as something to see to again.",
        inputSchema={
            "type": "object",
            "properties": _FINDING,
            "required": ["finding"],
        },
    ),
    Tool(
        name="snooze_platform_problem",
        description=(
            "Tell nobody of one problem of LuxSwirl's own for some minutes from now, 60 "
            "unless said, a day at most. One that still goes on then is told of."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_PROBLEM_ID,
                "minutes": {
                    "type": "integer",
                    "description": "From now, 1-1440. Defaults to 60.",
                },
            },
            "required": ["problem_id"],
        },
    ),
    Tool(
        name="unsnooze_platform_problem",
        description="Tell of a snoozed problem of LuxSwirl's own again.",
        inputSchema={
            "type": "object",
            "properties": _PROBLEM_ID,
            "required": ["problem_id"],
        },
    ),
    Tool(
        name="list_platform_alerts",
        description=(
            "The alerts about LuxSwirl itself: what each tells of, and who. "
            "list_alerts has those about checks."
        ),
        inputSchema=_NOTHING,
    ),
    Tool(
        name="get_platform_alert",
        description="One alert about LuxSwirl itself.",
        inputSchema=_BY_ID,
    ),
    Tool(
        name="create_platform_alert",
        description=(
            "Make an alert about LuxSwirl itself: one notification when a problem "
            "begins and one when it is over. With no conditions it tells of them all. "
            "Name two providers where there are two: one that fails is told of through "
            "the other."
        ),
        inputSchema=body_schema(PlatformAlertCreate),
    ),
    Tool(
        name="update_platform_alert",
        description=(
            "Change an alert about LuxSwirl itself: a field left out of `changes` is "
            "unchanged, and conditions and notification_provider_ids are each replaced "
            "whole. is_enabled turns it on or off."
        ),
        inputSchema=changes_schema(_ALERT_ID, PlatformAlertUpdate),
    ),
    Tool(
        name="delete_platform_alert",
        description="Delete an alert about LuxSwirl itself: it tells nobody again.",
        inputSchema=_BY_ID,
        annotations=DESTRUCTIVE,
    ),
    Tool(
        name="set_outside_watch",
        description=(
            "Give the address outside this server that is told every few minutes that "
            "it is alive (a Healthchecks.io check, or a heartbeat of another LuxSwirl), "
            "or change how often. No alert of LuxSwirl's own can say that LuxSwirl is "
            "down: whatever watches there says so when the calls stop. The address is "
            "a credential and is never shown again; alerting_health says how the calls "
            "go. Follow with call_outside_watch to try it."
        ),
        inputSchema=body_schema(OutsideWatchUpdate),
    ),
    Tool(
        name="call_outside_watch",
        description=(
            "Call the outside address now and say how it went. would_be_held_back says "
            "why the server would not make the call by itself: something keeps it from "
            "telling anybody anything."
        ),
        inputSchema=_NOTHING,
    ),
    Tool(
        name="delete_outside_watch",
        description=(
            "Forget the outside address: nothing is called again, and whatever watches "
            "there will say that the calls stopped."
        ),
        inputSchema=_NOTHING,
        annotations=DESTRUCTIVE,
    ),
]


def _alert_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("alert_id"), "alert_id")


def _problem_id(arguments: dict[str, Any]) -> UUID:
    return validate_uuid(arguments.get("problem_id"), "problem_id")


def _finding(arguments: dict[str, Any]) -> AlertingFinding:
    named = arguments.get("finding")
    if not isinstance(named, str) or named not in list(AlertingFinding):
        raise ValidationException(
            f"finding must be one of: {', '.join(AlertingFinding)}"
        )
    return AlertingFinding(named)


async def handle_alerting_health(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AlertingHealthCoreService.read(get_db(), principal().user.role)
    )


async def handle_add_starter_alerts(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AlertingHealthCoreService.add_starters(
            get_db(), parse_body(StarterAlertsCreate, arguments)
        )
    )


async def handle_accept_alerting_finding(
    arguments: dict[str, Any],
) -> list[TextContent]:
    finding = _finding(arguments)
    body = {key: value for key, value in arguments.items() if key != "finding"}
    return json_response(
        await AlertingChoiceCoreService.accept(
            get_db(),
            finding,
            parse_body(FindingAccept, body),
            principal().user.username,
        )
    )


async def handle_take_back_alerting_finding(
    arguments: dict[str, Any],
) -> list[TextContent]:
    await AlertingChoiceCoreService.take_back(
        get_db(), _finding(arguments), principal().user.username
    )
    return text_response("Shown as something to see to again")


async def _snooze(arguments: dict[str, Any], minutes: int | None) -> list[TextContent]:
    caller = principal()
    problem = await AlertingHealthCoreService.snooze(
        get_db(), _problem_id(arguments), minutes, caller.user.username
    )
    return json_response(
        problem.named_for(
            notifications=caller.may_read_notifications,
            agents=caller.may_read_agents,
        )
    )


async def handle_snooze_platform_problem(
    arguments: dict[str, Any],
) -> list[TextContent]:
    minutes = validate_int_range(
        arguments.get("minutes"),
        "minutes",
        default=SnoozeProblem().minutes,
        minimum=1,
        maximum=1440,
    )
    return await _snooze(arguments, minutes)


async def handle_unsnooze_platform_problem(
    arguments: dict[str, Any],
) -> list[TextContent]:
    return await _snooze(arguments, None)


async def handle_list_platform_alerts(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(await PlatformAlertCoreService.list_alerts(get_db()))


async def handle_get_platform_alert(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await PlatformAlertCoreService.get_alert(get_db(), _alert_id(arguments))
    )


async def handle_create_platform_alert(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await PlatformAlertCoreService.create_alert(
            get_db(), parse_body(PlatformAlertCreate, arguments)
        )
    )


async def handle_update_platform_alert(arguments: dict[str, Any]) -> list[TextContent]:
    alert_id = _alert_id(arguments)
    return json_response(
        await PlatformAlertCoreService.update_alert(
            get_db(), alert_id, changes_arg(PlatformAlertUpdate, arguments)
        )
    )


async def handle_delete_platform_alert(arguments: dict[str, Any]) -> list[TextContent]:
    await PlatformAlertCoreService.delete_alert(get_db(), _alert_id(arguments))
    return text_response("Platform alert deleted")


async def handle_set_outside_watch(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(
        await AliveCallCoreService.configure(
            get_db(), parse_body(OutsideWatchUpdate, arguments)
        )
    )


async def handle_call_outside_watch(arguments: dict[str, Any]) -> list[TextContent]:
    return json_response(await AliveCallCoreService.call_now())


async def handle_delete_outside_watch(arguments: dict[str, Any]) -> list[TextContent]:
    await AliveCallCoreService.forget(get_db())
    return text_response("The outside address is forgotten")


HANDLERS = {
    "alerting_health": handle_alerting_health,
    "add_starter_alerts": handle_add_starter_alerts,
    "accept_alerting_finding": handle_accept_alerting_finding,
    "take_back_alerting_finding": handle_take_back_alerting_finding,
    "snooze_platform_problem": handle_snooze_platform_problem,
    "unsnooze_platform_problem": handle_unsnooze_platform_problem,
    "list_platform_alerts": handle_list_platform_alerts,
    "get_platform_alert": handle_get_platform_alert,
    "create_platform_alert": handle_create_platform_alert,
    "update_platform_alert": handle_update_platform_alert,
    "delete_platform_alert": handle_delete_platform_alert,
    "set_outside_watch": handle_set_outside_watch,
    "call_outside_watch": handle_call_outside_watch,
    "delete_outside_watch": handle_delete_outside_watch,
}
