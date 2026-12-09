"""The minute figure an agent's clock lead is shown as.

One rounding for the agents page's "clock N min fast" badge and for the
report's decision whether that badge changed (`CheckResultCoreService`), so
the row is written exactly when what the badge says would change.
"""


def shown_minutes(seconds: int) -> int:
    """`seconds` of clock lead as whole minutes, half a minute rounding up."""
    return (seconds + 30) // 60
