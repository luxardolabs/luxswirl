"""
Agent run view service - an agent's runs as its panel draws them.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.models.enum_model import AgentRunState
from app.schemas.agent_run_schema import RUNS_KEPT, AgentRunResponse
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

# The badge of each state: its words, never its color alone, say what it is.
BADGES = {
    AgentRunState.RUNNING: ("Running", "success"),
    AgentRunState.STOPPED: ("Stopped cleanly", "neutral"),
    AgentRunState.SILENT: ("Went silent", "danger"),
    AgentRunState.UNKNOWN: ("Not known", "warning"),
}


@dataclass(frozen=True)
class Stretch:
    """A part of the timeline: the agent running, or the time after it `kind`."""

    kind: AgentRunState
    begins_at: datetime
    ends_at: datetime
    x: float
    width: float


def timeline(
    runs: list[AgentRunResponse], since: datetime, now: datetime
) -> list[Stretch]:
    """What the agent did from `since` to `now`, oldest first, from its runs newest
    first: each run, and the time from its end to the next one's start, which is of the
    kind the run ended in. That time is last, so it is drawn over the run beside it: an
    agent restarted at once shows where."""
    span = (now - since).total_seconds()
    ran: list[Stretch] = []
    between: list[Stretch] = []

    def stretch(kind: AgentRunState, begins: datetime, ends: datetime) -> Stretch:
        begins = max(begins, since)
        x = (begins - since).total_seconds() / span * WIDTH
        width = max((ends - begins).total_seconds() / span * WIDTH, _LEAST)
        x = min(x, WIDTH - width)
        return Stretch(kind, begins, ends, round(x, 2), round(width, 2))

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
            "runs": history.runs[:RUNS_LISTED],
            "badges": BADGES,
            "stretches": stretches,
            "since": since,
            "width": WIDTH,
            "runs_kept_at_most": RUNS_KEPT,
        }
