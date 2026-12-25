"""The fields the heartbeat form posts."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any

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
    resend_notification_after: Annotated[str, Form()] = ""
    enabled: Annotated[bool, Form()] = False

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)
