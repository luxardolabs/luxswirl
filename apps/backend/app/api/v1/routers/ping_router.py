"""
Ping router - the address a heartbeat's job calls as it starts, and when it ends.

The token in the path is the whole credential: all it can do is say what this one job
does. The end of what is sent with a call is kept (`core/job_output.py`). It takes POST alone: a chat's preview or a
mail scanner fetches an address it finds, and must not say a job ran.
"""

import asyncio
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.api.deps import HeartbeatToken, unknown_heartbeat
from app.core.heartbeat_call import HeartbeatCall
from app.core.job_output import KEPT_BYTES, LastBytes
from app.core.request_helpers import client_address
from app.db import get_db
from app.models.enum_model import HeartbeatCallKind
from app.schemas.envelope_schema import DataResponse, ErrorResponse
from app.schemas.ping_schema import PingAnswer
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.api.ping")

router = APIRouter(
    prefix="/ping",
    tags=["Heartbeats"],
    responses={
        404: {"model": ErrorResponse, "description": "No heartbeat has this address"},
        429: {"model": ErrorResponse, "description": "Called too often"},
        503: {
            "model": ErrorResponse,
            "description": "Not taken, its check is held by another write: send it again",
        },
    },
)


# How long a job has to send what it says; the call counts without the rest.
READ_SECONDS = 10.0

_SENDS_TEXT: dict[str, Any] = {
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
    Query(
        alias="rid",
        description="An id for this run, a UUID: the same on its start and on its end, "
        "for a job whose runs can overlap",
    ),
]


async def _take(
    request: Request,
    db: AsyncSession,
    token: str,
    response: Response,
    kind: HeartbeatCallKind,
    run_id: UUID | None,
    exit_status: int | None = None,
) -> DataResponse[PingAnswer]:
    """Read what the job sends, holding no database connection, and take its call."""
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
    call = HeartbeatCall(
        kind=kind,
        exit_status=exit_status,
        sent=said,
        text_whole=whole,
        run_id=run_id,
        source_address=client_address(request),
        user_agent=request.headers.get("user-agent"),
    )
    if not await HeartbeatCoreService.record_call(db, token, call):
        # Its check was deleted since the address was judged.
        raise unknown_heartbeat()
    return DataResponse(data=PingAnswer(received=True))


@router.post(
    "/{token}",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job ran",
    name="api.ping.store",
    openapi_extra=_SENDS_TEXT,
)
async def ping(
    request: Request,
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
    rid: RunId = None,
) -> DataResponse[PingAnswer]:
    """The job ended well."""
    return await _take(request, db, token, response, HeartbeatCallKind.SUCCESS, rid)


@router.post(
    "/{token}/fail",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job failed",
    name="api.ping.fail.store",
    openapi_extra=_SENDS_TEXT,
)
async def ping_fail(
    request: Request,
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
    rid: RunId = None,
) -> DataResponse[PingAnswer]:
    """The job ran and failed: its check is down at once."""
    return await _take(request, db, token, response, HeartbeatCallKind.FAIL, rid)


@router.post(
    "/{token}/start",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job starts",
    name="api.ping.start.store",
    openapi_extra=_SENDS_TEXT,
)
async def ping_start(
    request: Request,
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
    rid: RunId = None,
) -> DataResponse[PingAnswer]:
    """The job begins. It is no success: the check stays as it is until the job ends."""
    return await _take(request, db, token, response, HeartbeatCallKind.START, rid)


@router.post(
    "/{token}/log",
    response_model=DataResponse[PingAnswer],
    summary="Add a note",
    name="api.ping.log.store",
    openapi_extra=_SENDS_TEXT,
)
async def ping_log(
    request: Request,
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
    rid: RunId = None,
) -> DataResponse[PingAnswer]:
    """A note kept with the calls. It changes nothing else."""
    return await _take(request, db, token, response, HeartbeatCallKind.LOG, rid)


@router.post(
    "/{token}/{exit_status:int}",
    response_model=DataResponse[PingAnswer],
    summary="Say how the job ended by its exit status",
    name="api.ping.exit.store",
    openapi_extra=_SENDS_TEXT,
)
async def ping_exit(
    request: Request,
    token: HeartbeatToken,
    exit_status: Annotated[
        int, Path(ge=0, le=255, description="The job's exit status, `$?` in a shell")
    ],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
    rid: RunId = None,
) -> DataResponse[PingAnswer]:
    """The job ended with this exit status: 0 is a good end, 1 to 255 a failure."""
    return await _take(
        request, db, token, response, HeartbeatCallKind.EXIT, rid, exit_status
    )
