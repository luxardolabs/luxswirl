"""Check run tools: try a check before it is saved, or run a saved one now.

Each asks the agent through the core call its /api/v1/admin/checks route makes, then
waits for the answer. The asking is committed first, in a session of its own, or no
agent would see it, and only while the token that asks still holds; the waiting holds
none.
"""

import time
from typing import Any
from uuid import UUID

from mcp.types import TextContent, Tool

from app.db import conditions_of, session_held_to
from app.mcp.context import get_db
from app.mcp.formatting import json_response
from app.mcp.tools._base import (
    WHICH_ERROR_TO_READ,
    body_schema,
    principal,
    without,
)
from app.mcp.validators import (
    parse_body,
    validate_int_range,
    validate_optional_uuid,
    validate_uuid,
)
from app.models.enum_model import UserRole
from app.schemas.admin_check_schema import AdminCheckCreate
from app.schemas.check_run_schema import MAX_WAIT_SECONDS
from app.services.core.check_run_core_service import CheckRunCoreService

_DEFAULT_WAIT_SECONDS = 45

_WAIT: dict[str, Any] = {
    "wait_seconds": {
        "type": "integer",
        "minimum": 0,
        "maximum": MAX_WAIT_SECONDS,
        "description": (
            f"How long to wait for the result, 0-{MAX_WAIT_SECONDS}. Defaults to "
            f"{_DEFAULT_WAIT_SECONDS}. A run still open by then is answered as it is: "
            "read it again with get_check_run."
        ),
    }
}
_HOW = (
    "The agent takes the first run at its next report or heartbeat (usually seconds, "
    "at most its heartbeat interval), and those of the next 5 minutes at once. It runs "
    "one of yours at a time: the next waits for it. "
    "`status` says how it stands: finished has a `result`, whether the check passed or "
    "failed; failed has none, and `error` says why; waiting or running: call "
    f"get_check_run with its id. {WHICH_ERROR_TO_READ}"
)


def _test_schema() -> dict[str, Any]:
    """The body of a create, and how long to wait."""
    schema = body_schema(AdminCheckCreate)
    return {**schema, "properties": {**schema["properties"], **_WAIT}}


TOOLS: list[Tool] = [
    Tool(
        name="test_check",
        description=(
            "Try a check before you save it: run it once on `agent_id` and get its "
            "result. Takes the same settings as create_check. Nothing is saved, no "
            "result is stored and nobody is notified; its name, tags, parent and "
            "assignment are not read, and it is not retried. A synthetic check needs "
            f"an admin's token with checks:admin. {_HOW}"
        ),
        inputSchema=_test_schema(),
    ),
    Tool(
        name="run_check_now",
        description=(
            "Run a saved check now instead of at its next interval, and get its "
            "result. An enabled check's result is stored and judged by its alerts, as "
            "every run's is; a failed first attempt is answered at once, with "
            "`will_retry` when the agent tries it again before storing it. A disabled "
            "check runs once, and nothing is stored: use it to see that a check works "
            f"before you enable it. {_HOW}"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "check_id": {"type": "string", "description": "Check UUID"},
                "agent_id": {
                    "type": "string",
                    "description": (
                        "The agent to run it on; needed only when several run it"
                    ),
                },
                **_WAIT,
            },
            "required": ["check_id"],
        },
    ),
    Tool(
        name="get_check_run",
        description=(
            "A run test_check or run_check_now asked for, waiting for its end if it "
            "is still open. Your own runs, kept for an hour after they end. "
            f"{WHICH_ERROR_TO_READ}"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "Check run UUID"},
                **_WAIT,
            },
            "required": ["run_id"],
        },
    ),
]


def _wait(arguments: dict[str, Any]) -> int:
    return validate_int_range(
        arguments.get("wait_seconds"),
        "wait_seconds",
        default=_DEFAULT_WAIT_SECONDS,
        minimum=0,
        maximum=MAX_WAIT_SECONDS,
    )


def _left(answer_by: float) -> float:
    """What is left of the wait once the run is asked for: asking resolves the check's
    addresses, and the call as a whole is to be answered within the wait."""
    return max(0.0, answer_by - time.monotonic())


async def _once_ended(run_id: UUID, wait: float) -> list[TextContent]:
    return json_response(
        await CheckRunCoreService.wait_for(
            run_id,
            wait,
            reader_id=principal().user.id,
            reads_any=principal().user.role == UserRole.ADMIN,
            token_id=principal().token_id,
        )
    )


async def handle_test_check(arguments: dict[str, Any]) -> list[TextContent]:
    answer_by = time.monotonic() + _wait(arguments)
    data = parse_body(AdminCheckCreate, without(arguments, "wait_seconds"))
    async with session_held_to(conditions_of(get_db())) as db:
        run = await CheckRunCoreService.ask_to_test(
            db,
            data.agent_id,
            data.to_check_create(),
            asker_id=principal().user.id,
            actor_is_admin=principal().actor_is_admin,
            token_id=principal().token_id,
        )
    return await _once_ended(run.id, _left(answer_by))


async def handle_run_check_now(arguments: dict[str, Any]) -> list[TextContent]:
    answer_by = time.monotonic() + _wait(arguments)
    check_id = validate_uuid(arguments.get("check_id"), "check_id")
    agent_id = validate_optional_uuid(arguments.get("agent_id"), "agent_id")
    async with session_held_to(conditions_of(get_db())) as db:
        run = await CheckRunCoreService.ask_to_run(
            db,
            check_id,
            agent_id=agent_id,
            asker_id=principal().user.id,
            actor_is_admin=principal().actor_is_admin,
            token_id=principal().token_id,
        )
    return await _once_ended(run.id, _left(answer_by))


async def handle_get_check_run(arguments: dict[str, Any]) -> list[TextContent]:
    wait = _wait(arguments)
    return await _once_ended(validate_uuid(arguments.get("run_id"), "run_id"), wait)


HANDLERS = {
    "test_check": handle_test_check,
    "run_check_now": handle_run_check_now,
    "get_check_run": handle_get_check_run,
}
