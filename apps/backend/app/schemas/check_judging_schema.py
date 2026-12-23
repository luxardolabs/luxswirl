"""How a check is judged, and by which agents, as a change of it is decided."""

from dataclasses import dataclass
from typing import Any

from app.models.agent_model import Agent
from app.models.enum_model import AssignmentMode


@dataclass(frozen=True)
class Judging:
    """What a check is judged by, and what decides the agents that judge it."""

    statuses: frozenset[str]
    agent: Agent
    mode: AssignmentMode | None
    selector: dict[str, Any] | None
