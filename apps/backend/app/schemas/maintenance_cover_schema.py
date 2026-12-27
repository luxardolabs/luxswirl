"""What maintenance windows cover, as the alerts and the pages ask it."""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.core.maintenance_schedule import Opening, WindowSchedule, last_to_close
from app.models.enum_model import AlertTriggerType
from app.models.maintenance_window_model import MaintenanceHold


@dataclass(frozen=True)
class CoverRow:
    """What of a check says which windows cover it."""

    id: UUID
    agent_id: UUID
    placed: bool
    depends_on: UUID | None
    tags: frozenset[str]
    enabled: bool


@dataclass(frozen=True)
class WindowRow:
    """One window: when it is open, and what it names."""

    id: UUID
    name: str
    schedule: WindowSchedule
    tags: frozenset[str]
    check_ids: frozenset[UUID]
    agent_ids: frozenset[UUID]
    include_dependents: bool


@dataclass(frozen=True)
class Reach:
    """What one window covers. A check in `in_part` runs on several agents, of which
    it covers some."""

    checks: frozenset[UUID]
    in_part: frozenset[UUID]
    agents: frozenset[UUID]


@dataclass(frozen=True)
class HeldBy:
    """The window that holds a notification."""

    # None for one deleted since it held this.
    window_id: UUID | None
    name: str
    until: datetime
    # The agent it covers, when it covers the check through that one alone.
    agent_id: UUID | None = None

    def told(self) -> str:
        """Why the notification is not sent, as every page and answer says it."""
        return maintenance_reason(self.name)


def maintenance_reason(window_name: str) -> str:
    """Why a notification the window `window_name` held was not sent."""
    return f"maintenance: {window_name}"


@dataclass(frozen=True)
class HeldByWindow:
    """A hold, with what its alert is called and tells of."""

    hold: MaintenanceHold
    alert_name: str
    trigger_type: AlertTriggerType | None


@dataclass(frozen=True)
class SpokenFor:
    """Whose results say how a check is now, and since when they do."""

    agent_ids: frozenset[UUID]
    since: datetime | None

    def by(self, agent_id: UUID | None, measured_at: datetime) -> bool:
        """Whether a result of `agent_id`'s, measured then, is one of them."""
        return (agent_id is None or agent_id in self.agent_ids) and (
            self.since is None or measured_at >= self.since
        )


class AgentPayload(BaseModel):
    """What a queued notification's payload says of the agent it was found by."""

    agent_id: UUID | None = None


@dataclass
class Cover:
    """What the windows open around some moments cover, of the checks asked about."""

    windows: Mapping[UUID, WindowRow] = field(default_factory=dict)
    reach: Mapping[UUID, Reach] = field(default_factory=dict)
    # The agents that run each check now.
    runners: Mapping[UUID, Sequence[UUID]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._of_check: dict[UUID, list[WindowRow]] = defaultdict(list)
        self._of_agent: dict[UUID, list[WindowRow]] = defaultdict(list)
        for window_id, reach in self.reach.items():
            for check_id in reach.checks:
                self._of_check[check_id].append(self.windows[window_id])
            for agent_id in reach.agents:
                self._of_agent[agent_id].append(self.windows[window_id])

    def __bool__(self) -> bool:
        return bool(self.reach)

    @staticmethod
    def _holding(
        windows: Collection[WindowRow], at: datetime, agent_id: UUID | None = None
    ) -> HeldBy | None:
        open_now: list[tuple[Opening, WindowRow]] = [
            (opening, window)
            for window in windows
            if (opening := window.schedule.open_at(at)) is not None
        ]
        window = last_to_close(open_now)
        if window is None:
            return None
        until = max(opening.closes_at for opening, _ in open_now)
        return HeldBy(window.id, window.name, until, agent_id)

    def holds_agent(self, agent_id: UUID, at: datetime) -> HeldBy | None:
        """The window that covers the agent at `at`."""
        return self._holding(self._of_agent.get(agent_id, ()), at, agent_id)

    def holds_check(self, check_id: UUID, at: datetime) -> HeldBy | None:
        """The window that covers the check at `at`, wherever it runs: the check
        itself, or every agent that runs it."""
        held = self._holding(self._of_check.get(check_id, ()), at)
        if held is not None:
            return held
        by_agent = [
            self.holds_agent(agent_id, at)
            for agent_id in self.runners.get(check_id, ())
        ]
        covered = [each for each in by_agent if each is not None]
        if not covered or len(covered) < len(by_agent):
            return None
        first = min(covered, key=lambda each: each.until)
        return HeldBy(first.window_id, first.name, first.until)

    def holds_result(
        self, check_id: UUID, agent_id: UUID, moments: Collection[datetime]
    ) -> HeldBy | None:
        """The window that covers a result of `agent_id` at one of `moments`."""
        for at in moments:
            held = self.holds_check(check_id, at) or self.holds_agent(agent_id, at)
            if held is not None:
                return held
        return None

    def away(self, check_id: UUID, at: datetime) -> frozenset[UUID]:
        """Of the agents that run the check, those a window covers at `at`."""
        return frozenset(
            agent_id
            for agent_id in self.runners.get(check_id, ())
            if self.holds_agent(agent_id, at) is not None
        )
