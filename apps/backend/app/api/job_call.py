"""A job's call as the address it came by reads it: a heartbeat's own, or a group's."""

import asyncio
from typing import Annotated, Any
from uuid import UUID

from fastapi import Query, Request, Response
from pydantic import BeforeValidator
from starlette.requests import ClientDisconnect

from app.core.heartbeat_call import HeartbeatCall
from app.core.job_output import KEPT_BYTES, LastBytes
from app.core.query_params import empty_to_none
from app.core.request_helpers import client_address
from app.models.enum_model import HeartbeatCallKind
from app.shared.logger import get_logger

logger = get_logger("luxswirl.api.ping")

# How long a job has to send what it says; the call counts without the rest.
READ_SECONDS = 10.0

SENDS_TEXT: dict[str, Any] = {
    "requestBody": {
        "required": False,
        "description": f"What the job says, its log for one: text, of which the last "
        f"{KEPT_BYTES} bytes are kept for editors, and sent with the alert of a failure",
        "content": {"text/plain": {"schema": {"type": "string"}}},
    }
}

# The id a run's start and its end share, for runs of one job that overlap.
RunId = Annotated[
    UUID | None,
    BeforeValidator(empty_to_none),
    Query(
        alias="rid",
        description="An id for this run, a UUID: the same on its start and on its end, "
        "for a job whose runs can overlap",
    ),
]


async def read_call(
    request: Request,
    response: Response,
    kind: HeartbeatCallKind,
    run_id: UUID | None,
    exit_status: int | None = None,
) -> HeartbeatCall:
    """What the job says, read with no database connection held."""
    response.headers["Cache-Control"] = "no-store"
    said = LastBytes()
    whole = True
    # swallowed-exceptions: the job called, whether or not all it sent arrived.
    try:
        async with asyncio.timeout(READ_SECONDS):
            await said.read(request.stream())
    except TimeoutError, ClientDisconnect:
        whole = False
        logger.info("A job's call ended before all it sent was read")
    return HeartbeatCall(
        kind=kind,
        exit_status=exit_status,
        sent=said,
        text_whole=whole,
        run_id=run_id,
        source_address=client_address(request),
        user_agent=request.headers.get("user-agent"),
    )
