"""
Heartbeat activity - what each call of a job said, and its runs from start to end.

`HeartbeatCoreService.take_call` writes both, under the heartbeat's own lock. A start
opens a run; the call that ends it is the one with the same run id, or, for a start
without one, the next end without one, and a second start without one gives the first
up. A run is judged against the job's others by the rule of a check that answers slower
than usual (`core/usual_time.py`).
"""

import json
from datetime import datetime, timedelta
from statistics import fmean
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import server_start
from app.core.exceptions import NotFoundException
from app.core.heartbeat_call import HeartbeatCall
from app.core.telemetry import spanned
from app.core.usual_time import much_longer
from app.crud.heartbeat_activity_crud import HeartbeatActivityCRUD
from app.models.enum_model import (
    HeartbeatCallKind,
    HeartbeatRunState,
    UnusualRun,
    UserRole,
)
from app.models.heartbeat_call_model import HeartbeatCallRow
from app.models.heartbeat_model import Heartbeat
from app.models.heartbeat_run_model import HeartbeatRun
from app.schemas.heartbeat_activity_schema import (
    CALLS_KEPT,
    RUNS_KEPT,
    TEXT_KEPT_BYTES,
    EndedRun,
    HeartbeatCallDetail,
    HeartbeatCallPage,
    HeartbeatCallResponse,
    HeartbeatRunPage,
    HeartbeatRunResponse,
)
from app.schemas.pagination_schema import build_pagination
from app.services.core.mcp_audit_core_service import (
    storable_address,
    storable_user_agent,
)
from app.shared.credential_mask import mask_credentials

# A run is judged by the mean of the good ones before it: a week of a nightly job's,
# once there are enough of them to say what is usual.
USUAL_RUNS = 7
ENOUGH_RUNS = 5
# How much longer it is besides twice the usual. A run is timed by when its two calls
# arrive, and one that is sent again comes seconds late.
UNLIKE_BY_SECONDS = 10.0
# A run is given up once it began this long ago: as long as the longest period.
_GIVEN_UP_AFTER = timedelta(days=31)


def run_metrics(run_seconds: float) -> str:
    """The metrics of the result that ends a run. A run time is no response time, so it
    is no result's `latency_ms`: a latency alert would read it."""
    return json.dumps({"heartbeat": {"run_seconds": round(run_seconds, 3)}})


def unlike(seconds: float, usual: float) -> UnusualRun | None:
    """How a run of that time is unlike the usual one, if it is."""
    if much_longer(seconds, usual, by=UNLIKE_BY_SECONDS):
        return UnusualRun.LONGER
    if much_longer(usual, seconds, by=UNLIKE_BY_SECONDS):
        return UnusualRun.SHORTER
    return None


class HeartbeatActivityCoreService:
    """Keeps the calls and runs of heartbeats, and serves them."""

    @staticmethod
    @spanned(ids=("run_id",))
    async def start_run(
        db: AsyncSession, heartbeat: Heartbeat, run_id: UUID | None, now: datetime
    ) -> None:
        """A run begins. A start with the id of one going on is the same call sent
        again: that run began when it was first said."""
        await HeartbeatActivityCRUD.lose(
            db,
            heartbeat.check_id,
            without_id=run_id is None,
            before=now - _GIVEN_UP_AFTER,
        )
        if run_id is not None and await HeartbeatActivityCRUD.going_on(
            db, heartbeat.check_id, run_id
        ):
            return
        limit = heartbeat.max_run_seconds
        await HeartbeatActivityCRUD.add_run(
            db,
            HeartbeatRun(
                check_id=heartbeat.check_id,
                run_id=run_id,
                started_at=now,
                ends_by=now + timedelta(seconds=limit) if limit else None,
                state=HeartbeatRunState.RUNNING,
            ),
            kept=RUNS_KEPT,
        )

    @staticmethod
    @spanned()
    async def end_run(
        db: AsyncSession,
        heartbeat: Heartbeat,
        call: HeartbeatCall,
        now: datetime,
        *,
        failed: bool,
    ) -> EndedRun | None:
        """End the run `call` is the end of; None when it said no start. A good one is
        held against the others, but for one that began before this server did: its
        start may be an earlier run's, whose end and the next start were lost."""
        run = await HeartbeatActivityCRUD.going_on(db, heartbeat.check_id, call.run_id)
        if run is None:
            return None
        run.ended_at = now
        run.state = HeartbeatRunState.FAILED if failed else HeartbeatRunState.SUCCEEDED
        run.exit_status = call.exit_status
        seconds = (now - run.started_at).total_seconds()
        usual = None
        if not failed and run.started_at >= server_start.STARTED_AT:
            usual = await HeartbeatActivityCoreService._usual(db, run)
            run.unusual = unlike(seconds, usual) if usual is not None else None
        await HeartbeatActivityCRUD.save_run(db, run)
        heartbeat.last_run_seconds = seconds
        return EndedRun(seconds, usual if run.unusual is not None else None)

    @staticmethod
    @spanned()
    async def _usual(db: AsyncSession, run: HeartbeatRun) -> float | None:
        """How long the job's runs usually take; None while there are too few."""
        times = await HeartbeatActivityCRUD.times_of_good_runs(
            db, run.check_id, before=run.started_at, limit=USUAL_RUNS
        )
        return fmean(times) if len(times) >= ENOUGH_RUNS else None

    @staticmethod
    @spanned(ids=("check_id",))
    async def keep_call(
        db: AsyncSession,
        check_id: UUID,
        call: HeartbeatCall,
        now: datetime,
        *,
        failure: str | None,
        text: str | None,
        sent_text: bool,
    ) -> None:
        """Keep the call, with `text` when that is within what is stored."""
        await HeartbeatActivityCRUD.add_call(
            db,
            HeartbeatCallRow(
                check_id=check_id,
                called_at=now,
                kind=call.kind,
                exit_status=call.exit_status,
                run_id=call.run_id,
                failure=failure,
                source_address=storable_address(call.source_address),
                user_agent=storable_user_agent(call.user_agent),
                text=text,
                sent_text=sent_text,
            ),
            kept=CALLS_KEPT,
            text_bytes=TEXT_KEPT_BYTES,
        )

    # ── Reading ─────────────────────────────────────────────────────────────

    @staticmethod
    def _served(
        call: HeartbeatCallRow, role: UserRole, *, has_text: bool
    ) -> HeartbeatCallResponse:
        """A call as `role` reads it: a viewer when it came and what it meant alone."""
        viewer = role == UserRole.VIEWER
        return HeartbeatCallResponse(
            id=call.id,
            called_at=call.called_at,
            kind=call.kind,
            exit_status=call.exit_status,
            run_id=call.run_id,
            failure=mask_credentials(call.failure) if viewer else call.failure,
            source_address=None if viewer else call.source_address,
            user_agent=None if viewer else call.user_agent,
            sent_text=call.sent_text,
            has_text=has_text,
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_calls(
        db: AsyncSession,
        role: UserRole,
        check_id: UUID,
        *,
        page: int,
        per_page: int,
        kind: HeartbeatCallKind | None = None,
    ) -> HeartbeatCallPage:
        """One page of a heartbeat's calls, the newest first, without their texts."""
        rows, total = await HeartbeatActivityCRUD.list_calls(
            db, check_id, kind=kind, skip=(page - 1) * per_page, limit=per_page
        )
        return HeartbeatCallPage.of(
            [
                HeartbeatActivityCoreService._served(call, role, has_text=has_text)
                for call, has_text in rows
            ],
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_call(
        db: AsyncSession, role: UserRole, check_id: UUID, call_id: UUID
    ) -> HeartbeatCallDetail:
        """One call, with its text for an editor.

        Raises:
            NotFoundException: The heartbeat has no call of this id.
        """
        call = await HeartbeatActivityCRUD.get_call(db, check_id, call_id)
        if call is None:
            raise NotFoundException(f"Heartbeat call not found: {call_id}")
        return HeartbeatActivityCoreService._served_whole(call, role)

    @staticmethod
    def _served_whole(call: HeartbeatCallRow, role: UserRole) -> HeartbeatCallDetail:
        served = HeartbeatActivityCoreService._served(
            call, role, has_text=call.text is not None
        )
        return HeartbeatCallDetail(
            **served.model_dump(), text=None if role == UserRole.VIEWER else call.text
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def newest_calls(
        db: AsyncSession, role: UserRole, check_id: UUID, limit: int
    ) -> list[HeartbeatCallDetail]:
        """A heartbeat's newest calls, each with its text for an editor."""
        return [
            HeartbeatActivityCoreService._served_whole(call, role)
            for call in await HeartbeatActivityCRUD.newest_calls(db, check_id, limit)
        ]

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_runs(
        db: AsyncSession, check_id: UUID, *, page: int, per_page: int
    ) -> HeartbeatRunPage:
        """One page of a heartbeat's runs, the newest first."""
        rows, total = await HeartbeatActivityCRUD.list_runs(
            db, check_id, skip=(page - 1) * per_page, limit=per_page
        )
        return HeartbeatRunPage.of(
            [HeartbeatRunResponse.model_validate(run) for run in rows],
            build_pagination(page=page, per_page=per_page, total=total),
        )
