"""
Ping group router - the address the jobs of a heartbeat group call: `<key>/<name>`.

One key for the jobs of many machines, each told by the name after it, so one line with
`$(hostname)` works on every host. The key is the whole credential: it can call the
heartbeats of its group, and make one where the call says `?create=1`. As a heartbeat's
own address, it takes POST alone.
"""

from collections.abc import Mapping
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.convertors import StringConvertor, register_url_convertor

from app.api._job_call import SENDS_TEXT, RunId, read_call
from app.api.deps import HeartbeatGroupKey, SaidByCall, unknown_group_key
from app.core.heartbeat_group_key import KEY_IN_PATH
from app.db import get_db
from app.models.enum_model import HeartbeatCallKind
from app.schemas.base_schema import DisplayName
from app.schemas.envelope_schema import DataResponse, ErrorResponse
from app.schemas.heartbeat_group_schema import GroupPingAnswer
from app.services.core.heartbeat_group_core_service import HeartbeatGroupCoreService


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

# Held to a heartbeat's name before anything is looked up by it.
JobName = Annotated[
    DisplayName,
    Path(
        min_length=1,
        max_length=255,
        description="The job's name in its group, a hostname for one",
    ),
]
# One route for them all: two whose paths differ by a parameter's name alone are one
# operation to a client.
Ending = Annotated[
    str,
    Path(
        pattern=r"^(start|fail|log|25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])$",
        description="`start`, `fail`, `log`, or the job's exit status, 0 to 255, where 0 "
        "is a good end",
    ),
]
MayCreate = Annotated[
    bool,
    Query(
        description="Make the heartbeat when the group has none of this name, with the "
        "group's defaults"
    ),
]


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
    """Read what the job says, and hand its call over."""
    made = await HeartbeatGroupCoreService.take_call(
        db,
        key,
        name,
        await read_call(request, response, kind, run_id, exit_status),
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
    openapi_extra=SENDS_TEXT,
)
async def ping_group(
    request: Request,
    response: Response,
    key: HeartbeatGroupKey,
    name: JobName,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    said: SaidByCall,
    create: MayCreate = False,
    rid: RunId = None,
) -> DataResponse[GroupPingAnswer]:
    """The job of this name ended well.

    With a heartbeat's own token in place of the key, what follows it is the job's exit
    status (`<token>/$?`): 0 is a good end, 1 to 255 a failure.
    """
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
    "/{key:group_key}/{name}/{ending}",
    response_model=DataResponse[GroupPingAnswer],
    summary="Say that a group's job began, how it ended, or something to note",
    name="api.ping.group.ending.store",
    openapi_extra=SENDS_TEXT,
)
async def ping_group_ending(
    request: Request,
    response: Response,
    key: HeartbeatGroupKey,
    name: JobName,
    ending: Ending,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    said: SaidByCall,
    create: MayCreate = False,
    rid: RunId = None,
) -> DataResponse[GroupPingAnswer]:
    """The job of this name began, failed, sends a note, or ended with this exit
    status."""
    by_status = ending.isdigit()
    return await _take(
        request,
        response,
        db,
        key,
        name,
        HeartbeatCallKind.EXIT if by_status else HeartbeatCallKind(ending),
        create=create,
        said=said,
        run_id=rid,
        exit_status=int(ending) if by_status else None,
    )
