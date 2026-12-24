"""The states an alert's notification rows record (`notification_logs.notification_hash`).

An outage is the state an alert announces and later sees end: a check down, a
latency breached, a check or an agent silent. An SSL expiry alert has none: each
band its certificate reaches is a state of its own.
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
