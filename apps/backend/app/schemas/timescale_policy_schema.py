"""TimescaleDB's policies on LuxSwirl's tables, as they fail."""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True, slots=True)
class FailingPolicy:
    """A policy that failed since it last succeeded."""

    # TimescaleDB's name of what it does (policy_retention), and the table or aggregate.
    proc: str
    relation: str
    # In a row, up to the most that are counted.
    failures: int
    since: datetime
    error: str | None
    # Whether that error is a lock it did not get in time, and how long it has failed.
    met_a_lock: bool
    lasted: timedelta


@dataclass(frozen=True, slots=True)
class PolicyTrouble:
    """The policies that fail, in words: one trouble, whose cause is mostly one."""

    policies: tuple[FailingPolicy, ...]
    # Whether one failed often enough in a row to be told of.
    lasts: bool
    since: datetime
    # What may be left undone meanwhile, and what to do.
    stops: str
    remedy: str
