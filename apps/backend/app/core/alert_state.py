"""The states an alert's notification rows record (`notification_logs.notification_hash`).

An outage is the state an alert announces and later sees end: a check down, a
latency breached, a check or an agent silent. An SSL expiry alert has none: each
band its certificate reaches is a state of its own.

status_change and repeated_failure are one trigger by two names: each records a
check's state under its own name, and reads the other's as its own.
"""

from datetime import timedelta

from app.models.enum_model import AlertNews, AlertTriggerType, ShownStatus

# A threshold alert's two states. They name no value, so an edit of the
# threshold during a breach leaves the breach the alert announced.
THRESHOLD_BREACHED = "threshold:breached"
THRESHOLD_CLEAR = "threshold:ok"

# A no_data alert's states: the check silent, its silence its agents' own (told
# by the agent_offline alert), and reporting again.
CHECK_SILENT = "no_data:silent"
CHECK_SUPPRESSED = "no_data:agent_offline"
CHECK_REPORTING = "no_data:reporting"

# An SSL expiry alert's certificate outside every band it warns of, and one it
# warned of, in any band.
CERTIFICATE_SAFE = "ssl:ok"
CERTIFICATE_WARNED = "ssl:warned"

AGENT_OFFLINE = "agent_offline:offline"
AGENT_ONLINE = "agent_offline:online"

# A platform_health alert's: a problem of LuxSwirl's own, and its end. That of a
# provider that failed has a state of its own, since it is told whoever its start
# reached: with one provider, that is nobody.
PLATFORM_PROBLEM = "platform:problem"
PLATFORM_OVER = "platform:over"
PROVIDER_WORKS_AGAIN = "platform:provider_works_again"

# That a heartbeat group's key made heartbeats: news of a moment, told once, which nothing
# ends.
NEW_HEARTBEATS = "heartbeat_group:new"

# How long the end of a problem is looked for by an alert that has still to tell it (a
# snooze or a window held it). What was said of the problem is kept as long.
PLATFORM_END_TOLD_WITHIN = timedelta(days=30)

# Why a row recording an outage's unannounced end was not sent.
RECOVERY_NOT_ANNOUNCED = "Recovered; recovery not announced"

# The state of a row that records a parent's outage over a check, not the check's own
# state.
PARENT_DOWN = "parent_down"

# The state of each trigger's outage.
OUTAGE_STATES = {
    AlertTriggerType.STATUS_CHANGE: "status:down",
    AlertTriggerType.REPEATED_FAILURE: "repeated_failure:down",
    AlertTriggerType.THRESHOLD: THRESHOLD_BREACHED,
    AlertTriggerType.NO_DATA: CHECK_SILENT,
    AlertTriggerType.AGENT_OFFLINE: AGENT_OFFLINE,
    AlertTriggerType.PLATFORM_HEALTH: PLATFORM_PROBLEM,
}

# The names a check's own state, down or up, is recorded under.
_CHECK_STATE_NAMES = {
    AlertTriggerType.STATUS_CHANGE: "status",
    AlertTriggerType.REPEATED_FAILURE: "repeated_failure",
}
CHECK_DOWN = frozenset(f"{name}:down" for name in _CHECK_STATE_NAMES.values())
CHECK_UP = frozenset(f"{name}:up" for name in _CHECK_STATE_NAMES.values())

# The outage each recovery ends.
ENDED_OUTAGES = {
    **{f"{name}:up": f"{name}:down" for name in _CHECK_STATE_NAMES.values()},
    THRESHOLD_CLEAR: THRESHOLD_BREACHED,
    CHECK_REPORTING: CHECK_SILENT,
    AGENT_ONLINE: AGENT_OFFLINE,
    PLATFORM_OVER: PLATFORM_PROBLEM,
}


def by_status(trigger_type: AlertTriggerType | None) -> bool:
    """Whether an alert of this trigger goes by a check being down or up alone."""
    return trigger_type in _CHECK_STATE_NAMES


def recorded_as(outage: str) -> frozenset[str]:
    """Every state an outage in the state `outage` is recorded in."""
    return CHECK_DOWN if outage in CHECK_DOWN else frozenset({outage})


def told_before(outage: str) -> str:
    """The state of an alert switched on again whose last word was an outage in
    the state `outage`: what it finds now is a new state, so an outage is
    announced, and one that was told of and has ended since is told to have."""
    return f"before:{'check:down' if outage in CHECK_DOWN else outage}"


def told_as(outage: str) -> frozenset[str]:
    """`recorded_as(outage)`, and the state of an alert switched on again during
    it: an outage told of before that is one its end is told of after."""
    return recorded_as(outage) | {told_before(outage)}


def by_own_name(trigger_type: AlertTriggerType | None, state: str) -> str:
    """A check's recorded state as an alert of `trigger_type` names it; any other
    state, or any other trigger's, as it is."""
    name = _CHECK_STATE_NAMES.get(trigger_type) if trigger_type else None
    if name is None or state not in CHECK_DOWN | CHECK_UP:
        return state
    return f"{name}:{'down' if state in CHECK_DOWN else 'up'}"


# Every state a row about a check's own outage records: down, up, kept quiet by its
# parent, or told of before the alert was switched on again.
OUTAGE_NEWS = CHECK_DOWN | CHECK_UP | {PARENT_DOWN, told_before("status:down")}
# The triggers that tell of one.
OUTAGE_TRIGGERS = frozenset(_CHECK_STATE_NAMES)


def shown_as(state: str | None, success: bool | None) -> ShownStatus | None:
    """The status a notification of `state` told or would have told a person, `success`
    being whether its check passed; None on one that says neither."""
    if state in (CHECK_SILENT, CHECK_SUPPRESSED):
        return ShownStatus.NO_DATA
    if state == AGENT_OFFLINE:
        return ShownStatus.OFFLINE
    if success is None:
        return None
    return ShownStatus.UP if success else ShownStatus.DOWN


def news_in(state: str | None, *, success: bool) -> AlertNews | None:
    """The news of a notification decided in `state` by a release that did not say
    it, when it is not its check's status. Which side of a limit the latency was
    on is not in the state."""
    if state is None:
        return None
    if state.startswith("ssl:"):
        safe = state == CERTIFICATE_SAFE
        return AlertNews.CERTIFICATE_OK if safe else AlertNews.CERTIFICATE
    if state == CHECK_REPORTING:
        return AlertNews.REPORTING
    if state == AGENT_ONLINE:
        return AlertNews.ONLINE
    if state.startswith("platform:"):
        going_on = state == PLATFORM_PROBLEM
        return AlertNews.PROBLEM if going_on else AlertNews.PROBLEM_OVER
    if not success:
        return None
    return {
        THRESHOLD_BREACHED: AlertNews.LATENCY,
        THRESHOLD_CLEAR: AlertNews.LATENCY_OK,
    }.get(state)


def same_trigger(one: AlertTriggerType | None, other: AlertTriggerType | None) -> bool:
    """Whether two trigger types mean the same, so an alert changed from one to the
    other goes on with the outage it told of."""
    return one == other or (one in _CHECK_STATE_NAMES and other in _CHECK_STATE_NAMES)
