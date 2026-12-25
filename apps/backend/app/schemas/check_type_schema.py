"""
Check type schema - the check types v1 of the JSON API speaks of: those an agent runs.

v1's published contract lists its check types, so an answer holding another would
break a client written against it. A heartbeat, which no agent runs, has routes of
its own.
"""

from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, WithJsonSchema

from app.models.enum_model import CheckType

# In the order the contract lists them.
AGENT_CHECK_TYPES = tuple(kind for kind in CheckType if kind != CheckType.HEARTBEAT)

_SCHEMA: dict[str, Any] = {
    "type": "string",
    "title": "CheckType",
    "enum": [kind.value for kind in AGENT_CHECK_TYPES],
    "description": "Health check type executed by an agent.",
}


def _an_agents(kind: CheckType) -> CheckType:
    if kind not in AGENT_CHECK_TYPES:
        raise ValueError(f"a {kind.value} has routes of its own")
    return kind


def _none_for_others(kind: object) -> object:
    return None if kind == CheckType.HEARTBEAT else kind


# A type an agent runs: any other is refused.
AgentCheckType = Annotated[
    CheckType, AfterValidator(_an_agents), WithJsonSchema(_SCHEMA)
]
# The type of a check that may be a heartbeat, in an answer that may leave it out.
AgentCheckTypeOrNone = Annotated[
    AgentCheckType | None, BeforeValidator(_none_for_others)
]
