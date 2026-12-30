"""
Ping group router - the address the jobs of a heartbeat group call: `<key>/<name>`.

One key for the jobs of many machines, each told by the name after it, so one line with
`$(hostname)` works on every host. The key is the whole credential: it can call the
heartbeats of its group, and make one where the call says `?create=1`. As a heartbeat's
own address, it takes POST alone.
"""

import asyncio
from collections.abc import Mapping
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi import status as http_status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.convertors import StringConvertor, register_url_convertor
from starlette.requests import ClientDisconnect

from app.api.deps import HeartbeatGroupKey, unknown_group_key
from app.core.heartbeat_call import HeartbeatCall
from app.core.heartbeat_group_key import KEY_IN_PATH
from app.core.job_output import KEPT_BYTES, LastBytes
from app.core.request_helpers import client_address
from app.db import get_db
from app.models.enum_model import HeartbeatCallKind
from app.schemas.base_schema import DisplayName
from app.schemas.envelope_schema import DataResponse, ErrorResponse
from app.schemas.heartbeat_group_schema import SAID_BY_A_CALL, GroupPingAnswer
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.api.ping_group")


class _GroupKeyConvertor(StringConvertor):
    """A path segment that starts as a group's key does, right or wrong."""

    regex = KEY_IN_PATH


register_url_convertor("group_key", _GroupKeyConvertor())

router = APIRouter(
    prefix="/ping",
    tags=["Heartbeats"],
    responses={
        404: {
            "model": ErrorResponse,
            "description": "No group has this key, or the group has no heartbeat of "
            "this name and the call does not ask for one",
        },
        409: {
            "model": ErrorResponse,
            "description": "No heartbeat was made: the group holds its most, or one "
            "outside it has the name",
        },
        429: {"model": ErrorResponse, "description": "Called too often"},
        503: {
            "model": ErrorResponse,
            "description": "Not taken, its check is held by another write: send it again",
        },
    },
)

# How long a job has to send what it says; the call counts without the rest.
READ_SECONDS = 10.0

_BODY = {
    "requestBody": {
        "required": False,
        "description": f"What the job says, its log for one: text, of which the last "
        f"{KEPT_BYTES} bytes are read",
        "content": {"text/plain": {"schema": {"type": "string"}}},
    }
}

# Held to a heartbeat's name before anything is looked up by it.
JobName = Annotated[
    DisplayName,
    Path(
        min_length=1,
        max_length=255,
        description="The job's name in its group, a hostname for one",
    ),
]
MayCreate = Annotated[
    bool,
    Query(
        description="Make the heartbeat when the group has none of this name, with the "
        "group's defaults"
    ),
]
# The id that a run's start and its end share, for runs of one job that overlap.
RunId = Annotated[
    UUID | None,
    Query(alias="rid", description="A UUID that this run's start and end both name"),
]
_OTHERS = {"create", "rid"}


def _said(request: Request) -> dict[str, str]:
    """What the call says of the heartbeat it may make, by the query's own names.

    Raises:
        HTTPException: It says something no call may.
    """
    asked = request.query_params
    refused = sorted(set(asked) - _OTHERS - set(SAID_BY_A_CALL))
    if refused:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"A call cannot say this of a heartbeat: {', '.join(refused)[:200]}. "
            f"It can say {', '.join(SAID_BY_A_CALL)}",
        )
    return {field: asked[field] for field in SAID_BY_A_CALL if field in asked}


# What a call says of the heartbeat it may make.
Said = Annotated[Mapping[str, str], Depends(_said)]


async def _take(
    request: Request,
    response: Response,
    db: AsyncSession,
    key: str,
    name: str,
    kind: HeartbeatCallKind,
    *,
    create: bool,
    said: Mapping[str, str],
    run_id: UUID | None,
    exit_status: int | None = None,
) -> DataResponse[GroupPingAnswer]:
    """Read what the job sends, and hand its call over."""
    response.headers["Cache-Control"] = "no-store"
    sent, whole = LastBytes(), True
    # swallowed-exceptions: the job called, whether or not it finished saying why.
    try:
        async with asyncio.timeout(READ_SECONDS):
            await sent.read(request.stream())
    except TimeoutError, ClientDisconnect:
        whole = False
        logger.info("A job's call ended before all it sent was read")
    made = await HeartbeatGroupCoreService.take_call(
        db,
        key,
        name,
        HeartbeatCall(
            kind=kind,
            exit_status=exit_status,
            text=sent.text() if sent.anything else None,
            text_whole=whole,
            run_id=run_id,
            source_address=client_address(request),
            user_agent=request.headers.get("user-agent"),
        ),
        create=create,
        said=said,
    )
    if made is None:
        # The key was revoked or replaced since the address was judged.
        raise unknown_group_key()
    return DataResponse(data=GroupPingAnswer(received=True, created=made))


@router.post(
    "/{key:group_key}/{name}",
    response_model=DataResponse[GroupPingAnswer],
    summary="Say that a group's job ran",
    name="api.ping.group.store",
    openapi_extra=_BODY,
)
async def ping_group(
    request: Request,
    response: Response,
    key: HeartbeatGroupKey,
    name: JobName,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    said: Said,
    create: MayCreate = False,
    rid: RunId = None,
) -> DataResponse[GroupPingAnswer]:
    """The job of this name ended well."""
    return await _take(
        request,
        response,
        db,
        key,
        name,
        HeartbeatCallKind.SUCCESS,
        create=create,
        said=said,
        run_id=rid,
    )


@router.post(
    "/{key:group_key}/{name}/{exit_status:int}",
    response_model=DataResponse[GroupPingAnswer],
    summary="Say how a group's job ended, by its exit status",
    name="api.ping.group.exit.store",
    openapi_extra=_BODY,
)
async def ping_group_exit(
    request: Request,
    response: Response,
    key: HeartbeatGroupKey,
    name: JobName,
    exit_status: Annotated[int, Path(ge=0, le=255, description="0 is a good end")],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    said: Said,
    create: MayCreate = False,
    rid: RunId = None,
) -> DataResponse[GroupPingAnswer]:
    """The job of this name ended with this exit status."""
    return await _take(
        request,
        response,
        db,
        key,
        name,
        HeartbeatCallKind.EXIT,
        create=create,
        said=said,
        run_id=rid,
        exit_status=exit_status,
    )


@router.post(
    "/{key:group_key}/{name}/{ending}",
    response_model=DataResponse[GroupPingAnswer],
    summary="Say that a group's job began, failed or has something to note",
    name="api.ping.group.ending.store",
    openapi_extra=_BODY,
)
async def ping_group_ending(
    request: Request,
    response: Response,
    key: HeartbeatGroupKey,
    name: JobName,
    ending: Literal["start", "fail", "log"],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    said: Said,
    create: MayCreate = False,
    rid: RunId = None,
) -> DataResponse[GroupPingAnswer]:
    """The job of this name began, failed, or sends a note."""
    return await _take(
        request,
        response,
        db,
        key,
        name,
        HeartbeatCallKind(ending),
        create=create,
        said=said,
        run_id=rid,
    )
