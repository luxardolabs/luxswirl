"""What a heartbeat's panel says of its job's calls and runs."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.heartbeat_words import allowed_text, run_time_text
from app.models.enum_model import HeartbeatCallKind, HeartbeatRunState, UserRole
from app.schemas.heartbeat_activity_schema import (
    HeartbeatCallDetail,
    HeartbeatRunResponse,
)
from app.schemas.heartbeat_schema import HeartbeatCreate, HeartbeatResponse
from app.services.core.heartbeat_activity_core_service import (
    HeartbeatActivityCoreService,
)
from app.services.views._line_chart import ChartPoint, line_chart

# How many of each the panel lists, and how many runs its chart draws.
_CALLS_SHOWN = 20
_RUNS_SHOWN = 10
_RUNS_DRAWN = 60

_SAID = {
    HeartbeatCallKind.START: "Started",
    HeartbeatCallKind.SUCCESS: "Ended well",
    HeartbeatCallKind.FAIL: "Failed",
    HeartbeatCallKind.EXIT: "Exit status",
    HeartbeatCallKind.LOG: "Note",
}
_ENDED = {
    HeartbeatRunState.RUNNING: "Running",
    HeartbeatRunState.SUCCEEDED: "Ended well",
    HeartbeatRunState.FAILED: "Failed",
    HeartbeatRunState.LOST: "No end heard",
}


def _call_row(call: HeartbeatCallDetail) -> dict[str, Any]:
    said = _SAID[call.kind] if call.kind else "Unknown"
    if call.exit_status is not None:
        said = f"{said} {call.exit_status}"
    return {
        "at": call.called_at,
        "said": said,
        "failure": call.failure,
        "came_from": ", ".join(filter(None, (call.source_address, call.user_agent))),
        "text": call.text,
        "no_longer_kept": call.sent_text and not call.has_text,
    }


def _run_row(run: HeartbeatRunResponse) -> dict[str, Any]:
    notes = []
    if run.overran_at is not None:
        notes.append("past its limit")
    if run.unusual is not None:
        notes.append(f"much {run.unusual.value} than usual")
    return {
        "started_at": run.started_at,
        "took": run_time_text(run.run_seconds) if run.run_seconds is not None else "-",
        "ended": _ENDED[run.state] if run.state else "Unknown",
        "failed": run.state is HeartbeatRunState.FAILED or run.overran_at is not None,
        "note": ", ".join(notes),
    }


def standing_text(beat: HeartbeatResponse | HeartbeatCreate) -> str:
    """What its runs and calls are held to, in a few sentences; empty for nothing."""
    standing = []
    if beat.max_run_seconds is not None:
        standing.append(f"One run may take {allowed_text(beat.max_run_seconds)}.")
    if beat.must_contain:
        standing.append(f"Its text must have: {', '.join(beat.must_contain)}.")
    if beat.must_not_contain:
        standing.append(f"Its text must not have: {', '.join(beat.must_not_contain)}.")
    if beat.tell_unusual_runs:
        standing.append("A run unlike the others is a failure.")
    return " ".join(standing)


async def heartbeat_activity(
    db: AsyncSession, role: UserRole, beat: HeartbeatResponse
) -> dict[str, Any]:
    """The panel's lists of calls and runs, the chart of run times, and what the job
    is held to in a sentence."""
    runs = (
        await HeartbeatActivityCoreService.list_runs(
            db, beat.id, page=1, per_page=_RUNS_DRAWN
        )
    ).items
    return {
        "late": beat.late,
        "running_since": beat.running_since,
        "standing": standing_text(beat),
        "run_chart": line_chart(
            [
                ChartPoint(
                    run.run_seconds,
                    run.state is HeartbeatRunState.SUCCEEDED,
                    run.started_at.isoformat(),
                )
                for run in reversed(runs)
                if run.run_seconds is not None
            ],
            run_time_text,
            spelled=True,
            time_format="%b %-d %H:%M",
        ),
        "runs": [_run_row(run) for run in runs[:_RUNS_SHOWN]],
        "calls": [
            _call_row(call)
            for call in await HeartbeatActivityCoreService.newest_calls(
                db, role, beat.id, _CALLS_SHOWN
            )
        ],
    }
