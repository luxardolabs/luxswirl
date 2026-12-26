"""What a check needs of an agent beyond what every agent can do."""

from collections.abc import Collection, Mapping
from typing import Any

from app.shared.agent_protocol import (
    FEATURE_ACCEPTED_STATUSES,
    FEATURE_ASSERTIONS,
    FEATURE_CHECK_RUNS,
    FEATURE_TCP_TLS,
)

# The settings of `check_config` an agent judges by only when it names a feature: any
# other ignores them, and judges by the status, or the open port, alone.
FEATURE_OF = {
    "accepted_statuses": FEATURE_ACCEPTED_STATUSES,
    "assertions": FEATURE_ASSERTIONS,
    "tls": FEATURE_TCP_TLS,
}
# Every feature a check can need.
CHECK_FEATURES = frozenset(FEATURE_OF.values())


def listed(config: Mapping[str, Any] | None, field: str) -> list[Any]:
    """The entries of the list `field` of a stored config; none when it has none.
    Assertions stored as anything else are one entry no agent can judge: read as none,
    the check would pass unjudged. `tls` is a switch: on, it is its only entry."""
    value = (config or {}).get(field)
    if field == "tls":
        return [True] if value is True else []
    if isinstance(value, list):
        return value
    return [{}] if field == "assertions" and value is not None else []


def needed_features(
    check_type: str | None, config: Mapping[str, Any] | None
) -> frozenset[str]:
    """The features an agent must name to judge a check of this type and
    `check_config`. A setting of another type, which a release that did not know it
    kept through a change of type, asks for nothing: `tls` is a tcp check's, and the
    rest are not."""
    return frozenset(
        feature
        for field, feature in FEATURE_OF.items()
        if (field == "tls") == (check_type == "tcp") and listed(config, field)
    )


def can_judge(features: Collection[str] | None, needed: Collection[str]) -> bool:
    """Whether an agent naming `features` can judge a check that needs `needed`."""
    return set(needed) <= set(features or ())


def can_run_when_asked(features: Collection[str] | None) -> bool:
    """Whether an agent naming `features` runs a check when someone asks."""
    return FEATURE_CHECK_RUNS in (features or ())
