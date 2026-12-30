"""What the result of a call that never came says of it: when the call was due.

A missed call is stored as any failure is, and so is the job's own word that it failed.
This is what tells the two apart, and from when a check above is asked about (`ParentOutageCoreService`).
"""

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

_SECTION = "heartbeat"
_DUE_AT = "due_at"


def missed_call_metrics(due_at: datetime) -> str:
    """The metrics of a missed call that was due, its grace not counted, at `due_at`."""
    return json.dumps({_SECTION: {_DUE_AT: due_at.isoformat()}})


def missed_call_due(metrics: Mapping[str, Any]) -> datetime | None:
    """When the call that a heartbeat's result says was missed was due; None for a
    result that is no missed call."""
    section = metrics.get(_SECTION)
    due_at = section.get(_DUE_AT) if isinstance(section, Mapping) else None
    if not isinstance(due_at, str):
        return None
    try:
        due = datetime.fromisoformat(due_at)
    except ValueError:
        return None
    return due if due.tzinfo is not None else None
