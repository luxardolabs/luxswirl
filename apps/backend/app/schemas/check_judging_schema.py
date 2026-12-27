"""How a check is judged, and by which agents, as a change of it is decided."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.core.agent_features import FEATURE_OF, listed
from app.models.agent_model import Agent
from app.models.enum_model import AssignmentMode


def judging_rules(
    config: Mapping[str, Any] | None, latency_fail_ms: int | None
) -> frozenset[str]:
    """What only an agent with a feature can judge a check of this `check_config` and
    latency limit by, in no order: the same rules listed another way judge alike."""
    rules = [(field, rule) for field in FEATURE_OF for rule in listed(config, field)]
    if latency_fail_ms is not None:
        rules.append(("latency_fail_ms", latency_fail_ms))
    return frozenset(json.dumps(rule, sort_keys=True) for rule in rules)


@dataclass(frozen=True)
class Judging:
    """What a check is judged by, and what decides the agents that judge it."""

    rules: frozenset[str]
    needed: frozenset[str]
    agent: Agent
    mode: AssignmentMode | None
    selector: dict[str, Any] | None
