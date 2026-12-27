"""
Alert trigger type schema - the triggers v1 of the JSON API speaks of: those of checks.

v1's published contract lists its trigger types, so an answer holding another would
break a client written against it. A platform_health alert, which is about LuxSwirl
itself and no check, has routes of its own.
"""

from typing import Annotated, Any

from pydantic import AfterValidator, WithJsonSchema

from app.models.enum_model import AlertTriggerType

# In the order the contract lists them.
CHECK_TRIGGER_TYPES = tuple(
    kind for kind in AlertTriggerType if kind != AlertTriggerType.PLATFORM_HEALTH
)

_SCHEMA: dict[str, Any] = {
    "type": "string",
    "title": "AlertTriggerType",
    "enum": [kind.value for kind in CHECK_TRIGGER_TYPES],
    "description": "Condition under which an alert rule fires.",
}


def _a_checks(kind: AlertTriggerType) -> AlertTriggerType:
    if kind not in CHECK_TRIGGER_TYPES:
        raise ValueError(f"a {kind.value} alert has routes of its own")
    return kind


# A trigger about checks: any other is refused.
CheckTriggerType = Annotated[
    AlertTriggerType, AfterValidator(_a_checks), WithJsonSchema(_SCHEMA)
]
