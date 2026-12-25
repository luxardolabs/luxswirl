"""
Ping router - the address a heartbeat's job calls when it ends.

The token in the path is the whole credential: all it can do is say that this one
job ran, or failed. Anything a job sends is ignored. It takes POST alone: a chat's
preview or a mail scanner fetches an address it finds, and must not say a job ran.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import HeartbeatToken, unknown_heartbeat
from app.db import get_db
from app.schemas.envelope_schema import DataResponse, ErrorResponse
from app.schemas.ping_schema import PingAnswer
from app.services.core.heartbeat_core_service import HeartbeatCoreService

router = APIRouter(
    prefix="/ping",
    tags=["Heartbeats"],
    responses={
        404: {"model": ErrorResponse, "description": "No heartbeat has this address"},
        429: {"model": ErrorResponse, "description": "Called too often"},
    },
)


async def _record(
    db: AsyncSession, token: str, response: Response, *, failed: bool
) -> DataResponse[PingAnswer]:
    response.headers["Cache-Control"] = "no-store"
    if not await HeartbeatCoreService.record_call(db, token, failed=failed):
        # Its check was deleted since the address was judged.
        raise unknown_heartbeat()
    return DataResponse(data=PingAnswer(received=True))


@router.post(
    "/{token}",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job ran",
    name="api.ping.store",
)
async def ping(
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
) -> DataResponse[PingAnswer]:
    """The job ended well."""
    return await _record(db, token, response, failed=False)


@router.post(
    "/{token}/fail",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job failed",
    name="api.ping.fail.store",
)
async def ping_fail(
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
) -> DataResponse[PingAnswer]:
    """The job ran and failed: its check is down at once."""
    return await _record(db, token, response, failed=True)
