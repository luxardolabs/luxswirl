"""What a check needs of an agent beyond what every agent can do."""

from collections.abc import Collection, Mapping
from typing import Any

from app.core.secret_use import refers_to_secrets
from app.shared.agent_protocol import (
    FEATURE_ACCEPTED_STATUSES,
    FEATURE_ASSERTIONS,
    FEATURE_CHECK_RUNS,
    FEATURE_LATENCY_LIMIT,
    FEATURE_REQUEST,
    FEATURE_SCRIPT_PARAMS,
    FEATURE_SECRETS,
    FEATURE_TCP_TLS,
)

# The settings of `check_config` an agent asks and judges by only when it names a
# feature: any other ignores them, asks without them, and judges by the status, or the
# open port, alone.
FEATURE_OF = {
    "accepted_statuses": FEATURE_ACCEPTED_STATUSES,
    "assertions": FEATURE_ASSERTIONS,
    "headers": FEATURE_REQUEST,
    "body": FEATURE_REQUEST,
    "connect_to": FEATURE_REQUEST,
    "tls": FEATURE_TCP_TLS,
}
# Those that are no list: one is what it holds, whole.
_WHOLE = frozenset({"headers", "body", "connect_to"})
# The types judged by the HTTP answer they get, by name: the check model imports this
# module, so it imports no model.
_ANSWERED = frozenset({"http", "json"})
# The type judged by an open port, and by the TLS handshake on it.
_CONNECTED = frozenset({"tcp"})
# Every feature a check can need.
CHECK_FEATURES = frozenset(FEATURE_OF.values()) | {
    FEATURE_LATENCY_LIMIT,
    FEATURE_SECRETS,
    FEATURE_SCRIPT_PARAMS,
}
# What a synthetic check's script is given that an agent of an earlier release cannot
# give it. `script_takes` is how many of its parameters it names (`scripted_config`); a
# shared script may come to name them all.
_SCRIPT_GIVEN = ("script_ref", "script_params", "script_secrets")


def listed(config: Mapping[str, Any] | None, field: str) -> list[Any]:
    """The entries of `field` of a stored config; none when it has none.
    Assertions stored as anything else are one entry no agent can judge: read as none,
    the check would pass unjudged. `tls` is a switch: on, it is its only entry."""
    value = (config or {}).get(field)
    if field == "tls":
        return [True] if value is True else []
    if field in _WHOLE:
        return [value] if value else []
    if isinstance(value, list):
        return value
    return [{}] if field == "assertions" and value is not None else []


def needed_features(
    check_type: str | None,
    config: Mapping[str, Any] | None,
    latency_fail_ms: int | None,
) -> frozenset[str]:
    """The features an agent must name to run a check of this type and `check_config`
    that fails past `latency_fail_ms`: an agent that does not know the limit would
    report a slow run as a good one. A setting of another type, which a release that
    did not know it kept through a change of type, asks for nothing: `tls` is a tcp
    check's, and the rest are of the types judged by an answer."""
    needed = {
        feature
        for field, feature in FEATURE_OF.items()
        if check_type in (_CONNECTED if field == "tls" else _ANSWERED)
        and listed(config, field)
    }
    given = config if config and check_type == "synthetic" else {}
    if any(given.get(field) for field in _SCRIPT_GIVEN) or (
        (given.get("script_takes") or 1) > 1
    ):
        needed.add(FEATURE_SCRIPT_PARAMS)
    if check_type and refers_to_secrets(check_type, config):
        # One that knows of none would send the reference as it is written.
        needed.add(FEATURE_SECRETS)
    if latency_fail_ms is not None:
        needed.add(FEATURE_LATENCY_LIMIT)
    return frozenset(needed)


def can_judge(features: Collection[str] | None, needed: Collection[str]) -> bool:
    """Whether an agent naming `features` can judge a check that needs `needed`."""
    return set(needed) <= set(features or ())


def can_run_when_asked(features: Collection[str] | None) -> bool:
    """Whether an agent naming `features` runs a check when someone asks."""
    return FEATURE_CHECK_RUNS in (features or ())
