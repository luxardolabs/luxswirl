"""The alerts an install should have, offered with its first provider and wherever one is
missing. They are ordinary alerts: once made, a person edits or deletes them as any."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.models.enum_model import AlertTriggerType, StarterAlert

_DAILY = 24 * 60


@dataclass(frozen=True, slots=True)
class Starter:
    """One alert as it is made. Those of checks are global."""

    name: str
    description: str
    trigger_type: AlertTriggerType
    trigger_config: Mapping[str, Any]
    resend_interval_minutes: int | None = _DAILY


STARTERS: dict[StarterAlert, Starter] = {
    StarterAlert.CHECK_DOWN: Starter(
        "Check down",
        "Any check that fails three times in a row, and its return",
        AlertTriggerType.STATUS_CHANGE,
        {"on_status": ["error"], "consecutive_failures": 3},
    ),
    StarterAlert.AGENT_OFFLINE: Starter(
        "Agent offline",
        "Any agent that sends no heartbeat, and its return",
        AlertTriggerType.AGENT_OFFLINE,
        {"missed_intervals": 3},
    ),
    StarterAlert.NO_DATA: Starter(
        "Check silent",
        "Any check whose results stop coming while its agent runs",
        AlertTriggerType.NO_DATA,
        {"missed_intervals": 3},
    ),
    StarterAlert.CERTIFICATE: Starter(
        "Certificate expiring",
        "Any certificate with 30, 14, 7 and 1 days left",
        AlertTriggerType.SSL_CERT_EXPIRY,
        {"days_thresholds": [30, 14, 7, 1]},
        resend_interval_minutes=None,
    ),
    StarterAlert.PLATFORM_HEALTH: Starter(
        "LuxSwirl itself",
        "Agents near their limits or losing results, providers and jobs that fail, "
        "alerts nobody decides or sends",
        AlertTriggerType.PLATFORM_HEALTH,
        {},
    ),
}

# Which starter each trigger stands for: an install that has one lacks nothing there.
_STANDS_FOR = {starter.trigger_type: kind for kind, starter in STARTERS.items()} | {
    AlertTriggerType.REPEATED_FAILURE: StarterAlert.CHECK_DOWN
}


def stands_for(trigger: AlertTriggerType | None) -> StarterAlert | None:
    """Which starter an alert with this trigger is one of, if any."""
    return _STANDS_FOR.get(trigger) if trigger is not None else None


def missing_among(triggers: set[AlertTriggerType | None]) -> list[StarterAlert]:
    """The starters an install whose alerts have these triggers has none of."""
    had = {_STANDS_FOR[trigger] for trigger in triggers if trigger in _STANDS_FOR}
    return [kind for kind in StarterAlert if kind not in had]
