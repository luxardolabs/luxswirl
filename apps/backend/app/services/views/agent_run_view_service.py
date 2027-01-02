"""
Agent run view service - an agent's runs as its panel draws them.
"""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.telemetry import spanned
from app.models.enum_model import AgentRunState
from app.schemas.agent_run_schema import (
    RUNS_KEPT,
    AgentRunResponse,
    RunStretch,
)
from app.schemas.auth_schema import AuthedUser
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_run_core_service import AgentRunCoreService

# How far back the timeline goes, and how many runs are listed under it.
TIMELINE = timedelta(days=30)
RUNS_LISTED = 20

# The timeline's width in the drawing's own units, and the least a stretch takes, so
# a run of a minute shows in a month.
WIDTH = 1000
_LEAST = 3

# What the panel calls each state, its badge, and how the timeline fills it. The words
# and the pattern say what it is, never a color alone.
BADGES = {
    AgentRunState.RUNNING: ("Running", "success"),
    AgentRunState.STOPPED: ("Stopped cleanly", "neutral"),
    AgentRunState.SILENT: ("Went silent", "danger"),
    AgentRunState.UNKNOWN: ("Not known", "warning"),
}
FILLS = {
    AgentRunState.RUNNING: "rgb(var(--color-state-up))",
    AgentRunState.STOPPED: "rgb(var(--color-canvas))",
    AgentRunState.SILENT: "url(#runs-silent)",
    AgentRunState.UNKNOWN: "url(#runs-unknown)",
}
LEGEND = (
    (FILLS[AgentRunState.RUNNING], "Running"),
    (FILLS[AgentRunState.SILENT], "Silent, with no word that it was stopping"),
    (FILLS[AgentRunState.STOPPED], "Stopped cleanly"),
    (
        FILLS[AgentRunState.UNKNOWN],
        "Not known: it was held out, or the server was being upgraded",
    ),
)


def timeline(
    runs: list[AgentRunResponse], since: datetime, now: datetime
) -> list[RunStretch]:
    """What the agent did from `since` to `now`, oldest first, from its runs newest
    first: each run, and the time from its end to the next one's start, which is of the
    kind the run ended in. That time is last, so it is drawn over the run beside it: an
    agent restarted at once shows where."""
    span = (now - since).total_seconds()
    ran: list[RunStretch] = []
    between: list[RunStretch] = []

    def stretch(kind: AgentRunState, begins: datetime, ends: datetime) -> RunStretch:
        begins = max(begins, since)
        x = (begins - since).total_seconds() / span * WIDTH
        width = max((ends - begins).total_seconds() / span * WIDTH, _LEAST)
        x = min(x, WIDTH - width)
        return RunStretch(
            kind=kind,
            label=BADGES[kind][0],
            fill=FILLS[kind],
            begins_at=begins,
            ends_at=ends,
            x=round(x, 2),
            width=round(width, 2),
        )

    next_start = now
    for run in runs:
        ended_at = run.ended_at or now
        if next_start > max(ended_at, since):
            between.append(stretch(run.state, ended_at, next_start))
        if ended_at > since:
            ran.append(stretch(AgentRunState.RUNNING, run.started_at, ended_at))
        next_start = min(next_start, run.started_at)
    return ran[::-1] + between[::-1]


class AgentRunViewService:
    """Context of the panel that shows an agent's runs."""

    @staticmethod
    @spanned(ids=("agent_id",))
    async def build_runs_context(
        db: AsyncSession, request: Request, current_user: AuthedUser, agent_id: UUID
    ) -> dict[str, Any]:
        """The agent's timeline, its figures and its newest runs."""
        agent = await AgentCoreService.get_agent(db, agent_id)
        history = await AgentRunCoreService.history(db, agent_id, limit=RUNS_KEPT)
        now = utc_now()
        # No further back than its runs are known.
        oldest = min((run.started_at for run in history.runs), default=now)
        since = max(now - TIMELINE, oldest)
        stretches = timeline(history.runs, since, now) if since < now else []
        return {
            "request": request,
            "current_user": current_user,
            "agent": agent,
            "history": history,
            "newest": history.runs[0] if history.runs else None,
            "run_rows": [
                {"run": run, "badge": BADGES[run.state]}
                for run in history.runs[:RUNS_LISTED]
            ],
            "legend": LEGEND,
            "stretches": stretches,
            "since": since,
            "width": WIDTH,
            "runs_kept_at_most": RUNS_KEPT,
        }
