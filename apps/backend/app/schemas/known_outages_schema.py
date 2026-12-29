"""Outages as they were read, and how far back they are all there."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.outage_span import OutageSpan


@dataclass(frozen=True)
class KnownOutages:
    """What `OutageCoreService` gives whatever tells of outages."""

    # Each check's, newest first.
    by_check: dict[UUID, list[OutageSpan]]
    # Later than was asked when there were more failures than one answer is made from.
    known_since: datetime
    # The agents' runs of failures they were put together from, whole from `runs_from`.
    runs: Sequence[Any]
    runs_from: datetime
