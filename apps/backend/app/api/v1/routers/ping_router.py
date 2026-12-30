"""
Ping router - the address a heartbeat's job calls as it starts, and when it ends.

The token in the path is the whole credential: all it can do is say what this one job
does. The end of what is sent with a call is kept (`core/job_output.py`). It takes POST
alone: a chat's preview or a mail scanner fetches an address it finds, and must not say a
job ran.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._job_call import SENDS_TEXT, RunId, read_call
from app.api.deps import HeartbeatToken, unknown_heartbeat
from app.db import get_db
from app.models.enum_model import HeartbeatCallKind
from app.schemas.envelope_schema import DataResponse, ErrorResponse
from app.schemas.ping_schema import PingAnswer
from app.services.core.heartbeat_core_service import HeartbeatCoreService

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


async def _take(
    request: Request,
    db: AsyncSession,
    token: str,
    response: Response,
    kind: HeartbeatCallKind,
    run_id: UUID | None,
    exit_status: int | None = None,
) -> DataResponse[PingAnswer]:
    """Read what the job says, and take its call."""
    call = await read_call(request, response, kind, run_id, exit_status)
    if not await HeartbeatCoreService.record_call(db, token, call):
        # Its check was deleted since the address was judged.
        raise unknown_heartbeat()
    return DataResponse(data=PingAnswer(received=True))


@router.post(
    "/{token}",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job ran",
    name="api.ping.store",
    openapi_extra=SENDS_TEXT,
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
    openapi_extra=SENDS_TEXT,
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
    openapi_extra=SENDS_TEXT,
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
    openapi_extra=SENDS_TEXT,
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
    name="api.ping.exit.store",
    # To OpenAPI this path and a group's `/{key}/{name}` are one, told by a parameter's
    # name alone: that operation says what this one takes.
    include_in_schema=False,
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
