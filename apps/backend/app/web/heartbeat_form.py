"""The fields the heartbeat form posts."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form


@dataclass(kw_only=True)
class HeartbeatFields:
    """The heartbeat form, making one or changing one."""

    display_name: Annotated[str, Form()]
    period: Annotated[int, Form(ge=1, le=100_000)]
    period_unit: Annotated[str, Form()]
    grace: Annotated[int, Form(ge=1, le=100_000)]
    grace_unit: Annotated[str, Form()]
    tags: Annotated[str, Form()] = ""
    description: Annotated[str, Form()] = ""
    enabled: Annotated[bool, Form()] = False
    depends_on_check_id: Annotated[UUID | None, Form()] = None

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)
