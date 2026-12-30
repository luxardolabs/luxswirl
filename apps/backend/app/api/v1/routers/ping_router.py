"""
Ping router - the address a heartbeat's job calls when it ends.

The token in the path is the whole credential: all it can do is say that this one
job ran, or failed. The end of what is sent with a failure is kept (`core/job_output.py`);
anything sent with a success is ignored. It takes POST alone: a chat's preview or a
mail scanner fetches an address it finds, and must not say a job ran.
"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.api.deps import HeartbeatToken, unknown_heartbeat
from app.core.heartbeat_call import HeartbeatCall
from app.core.heartbeat_token import heartbeat_digest
from app.core.job_output import KEPT_BYTES, LastBytes
from app.core.rate_limit import may_keep_ping_output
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


# How long a failed job has to send what it says; the call counts without it.
READ_SECONDS = 10.0


async def _record(
    db: AsyncSession,
    token: str,
    response: Response,
    call: HeartbeatCall,
) -> DataResponse[PingAnswer]:
    response.headers["Cache-Control"] = "no-store"
    if not await HeartbeatCoreService.record_call(db, token, call):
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
    return await _record(
        db, token, response, HeartbeatCall(kind=HeartbeatCallKind.SUCCESS)
    )


@router.post(
    "/{token}/fail",
    response_model=DataResponse[PingAnswer],
    summary="Say that the job failed",
    name="api.ping.fail.store",
    openapi_extra={
        "requestBody": {
            "required": False,
            "description": f"What the job says, its log for one: text, of which the "
            f"last {KEPT_BYTES} bytes are kept for editors and sent with the alert",
            "content": {"text/plain": {"schema": {"type": "string"}}},
        }
    },
)
async def ping_fail(
    request: Request,
    token: HeartbeatToken,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    response: Response,
) -> DataResponse[PingAnswer]:
    """The job ran and failed: its check is down at once."""
    said = LastBytes()
    # swallowed-exceptions: the job failed, whether or not it finished saying why.
    try:
        async with asyncio.timeout(READ_SECONDS):
            await said.read(request.stream())
    except TimeoutError, ClientDisconnect:
        logger.info("A failed job's call ended before all it sent was read")
    # Past what is stored, the failure counts and is told of without its text.
    kept = said.anything and may_keep_ping_output(heartbeat_digest(token))
    output = said.text() if kept else None
    return await _record(
        db, token, response, HeartbeatCall(kind=HeartbeatCallKind.FAIL, text=output)
    )
