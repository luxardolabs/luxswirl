"""The fields the summary report form posts."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form


@dataclass(kw_only=True)
class SummaryReportFields:
    """The summary report form, making one or changing one. The fields of a choice not
    made are not posted."""

    name: Annotated[str, Form()]
    frequency: Annotated[str, Form()]
    send_time: Annotated[str, Form()]
    time_zone: Annotated[str, Form()]
    scope: Annotated[str, Form()]
    is_enabled: Annotated[bool, Form()] = False
    weekday: Annotated[str | None, Form()] = None
    month_day: Annotated[int | None, Form(ge=1, le=31)] = None
    tags: Annotated[list[str] | None, Form()] = None
    status_page_id: Annotated[UUID | None, Form()] = None
    notification_provider_id: Annotated[UUID | None, Form()] = None

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)
