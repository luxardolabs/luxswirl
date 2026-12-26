"""What a check needs of an agent beyond what every agent can do."""

from collections.abc import Collection, Mapping
from typing import Any

from app.shared.agent_protocol import (
    FEATURE_ACCEPTED_STATUSES,
    FEATURE_ASSERTIONS,
    FEATURE_CHECK_RUNS,
)

# The settings of `check_config` an agent judges an answer by only when it names a
# feature: any other ignores them, and judges by the status alone.
FEATURE_OF = {
    "accepted_statuses": FEATURE_ACCEPTED_STATUSES,
    "assertions": FEATURE_ASSERTIONS,
}
# Every feature a check can need.
CHECK_FEATURES = frozenset(FEATURE_OF.values())


def listed(config: Mapping[str, Any] | None, field: str) -> list[Any]:
    """The entries of the list `field` of a stored config; none when it has none.
    Assertions stored as anything else are one entry no agent can judge: read as none,
    the check would pass unjudged."""
    value = (config or {}).get(field)
    if isinstance(value, list):
        return value
    return [{}] if field == "assertions" and value is not None else []


def needed_features(config: Mapping[str, Any] | None) -> frozenset[str]:
    """The features an agent must name to judge a check of this `check_config`."""
    return frozenset(
        feature for field, feature in FEATURE_OF.items() if listed(config, field)
    )


def can_judge(features: Collection[str] | None, needed: Collection[str]) -> bool:
    """Whether an agent naming `features` can judge a check that needs `needed`."""
    return set(needed) <= set(features or ())


def can_run_when_asked(features: Collection[str] | None) -> bool:
    """Whether an agent naming `features` runs a check when someone asks."""
    return FEATURE_CHECK_RUNS in (features or ())
