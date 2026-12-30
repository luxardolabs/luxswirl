"""The fields the heartbeat group form posts."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form


@dataclass(kw_only=True)
class HeartbeatGroupFields:
    """The heartbeat group form, making one or changing one."""

    name: Annotated[str, Form()]
    max_heartbeats: Annotated[int, Form(ge=1, le=100_000)]
    period_unit: Annotated[str, Form()]
    grace: Annotated[int, Form(ge=1, le=100_000)]
    grace_unit: Annotated[str, Form()]
    # Blank for a group whose jobs run on a schedule, which then stays.
    period: Annotated[int | None, Form(ge=1, le=100_000)] = None
    tags: Annotated[str, Form()] = ""
    depends_on_check_id: Annotated[UUID | None, Form()] = None
    description: Annotated[str, Form()] = ""

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)
