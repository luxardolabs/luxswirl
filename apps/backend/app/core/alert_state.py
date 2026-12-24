"""The states an alert's notification rows record (`notification_logs.notification_hash`).

An outage is the state an alert announces and later sees end: a check down, a
latency breached, a check or an agent silent. An SSL expiry alert has none: each
band its certificate reaches is a state of its own.

status_change and repeated_failure are one trigger by two names: each records a
check's state under its own name, and reads the other's as its own.
"""

from app.models.enum_model import AlertTriggerType

# A threshold alert's two states. They name no value, so an edit of the
# threshold during a breach leaves the breach the alert announced.
THRESHOLD_BREACHED = "threshold:breached"
THRESHOLD_CLEAR = "threshold:ok"

# A no_data alert's states: the check silent, its silence its agents' own (told
# by the agent_offline alert), and reporting again.
CHECK_SILENT = "no_data:silent"
CHECK_SUPPRESSED = "no_data:agent_offline"
CHECK_REPORTING = "no_data:reporting"

# An SSL expiry alert's certificate outside every band it warns of.
CERTIFICATE_SAFE = "ssl:ok"

AGENT_OFFLINE = "agent_offline:offline"
AGENT_ONLINE = "agent_offline:online"

# Why a row recording an outage's unannounced end was not sent.
RECOVERY_NOT_ANNOUNCED = "Recovered; recovery not announced"

# The state of each trigger's outage.
OUTAGE_STATES = {
    AlertTriggerType.STATUS_CHANGE: "status:down",
    AlertTriggerType.REPEATED_FAILURE: "repeated_failure:down",
    AlertTriggerType.THRESHOLD: THRESHOLD_BREACHED,
    AlertTriggerType.NO_DATA: CHECK_SILENT,
    AlertTriggerType.AGENT_OFFLINE: AGENT_OFFLINE,
}

# The names a check's own state, down or up, is recorded under.
_CHECK_STATE_NAMES = {
    AlertTriggerType.STATUS_CHANGE: "status",
    AlertTriggerType.REPEATED_FAILURE: "repeated_failure",
}
_CHECK_DOWN = frozenset(f"{name}:down" for name in _CHECK_STATE_NAMES.values())
_CHECK_UP = frozenset(f"{name}:up" for name in _CHECK_STATE_NAMES.values())

# The outage each recovery ends.
ENDED_OUTAGES = {
    **{f"{name}:up": f"{name}:down" for name in _CHECK_STATE_NAMES.values()},
    THRESHOLD_CLEAR: THRESHOLD_BREACHED,
    CHECK_REPORTING: CHECK_SILENT,
    AGENT_ONLINE: AGENT_OFFLINE,
}


def recorded_as(outage: str) -> frozenset[str]:
    """Every state an outage in the state `outage` is recorded in."""
    return _CHECK_DOWN if outage in _CHECK_DOWN else frozenset({outage})


def by_own_name(trigger_type: AlertTriggerType | None, state: str) -> str:
    """A check's recorded state as an alert of `trigger_type` names it; any other
    state, or any other trigger's, as it is."""
    name = _CHECK_STATE_NAMES.get(trigger_type) if trigger_type else None
    if name is None or state not in _CHECK_DOWN | _CHECK_UP:
        return state
    return f"{name}:{'down' if state in _CHECK_DOWN else 'up'}"


def same_trigger(one: AlertTriggerType | None, other: AlertTriggerType | None) -> bool:
    """Whether two trigger types mean the same, so an alert changed from one to the
    other goes on with the outage it told of."""
    return one == other or (one in _CHECK_STATE_NAMES and other in _CHECK_STATE_NAMES)
