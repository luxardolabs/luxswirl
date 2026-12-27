"""The fields the maintenance window form posts."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form


@dataclass(kw_only=True)
class MaintenanceWindowFields:
    """The maintenance window form, making one or changing one. The fields of the kind
    not chosen are not posted."""

    name: Annotated[str, Form()]
    kind: Annotated[str, Form()]
    time_zone: Annotated[str, Form()]
    starts_at: Annotated[str, Form()] = ""
    ends_at: Annotated[str, Form()] = ""
    days: Annotated[list[str] | None, Form()] = None
    start_time: Annotated[str, Form()] = ""
    duration: Annotated[int | None, Form(ge=1, le=10_080)] = None
    duration_unit: Annotated[str, Form()] = "hours"
    tags: Annotated[list[str] | None, Form()] = None
    agent_ids: Annotated[list[UUID] | None, Form()] = None
    check_ids: Annotated[list[UUID] | None, Form()] = None
    include_dependents: Annotated[bool, Form()] = False
    show_on_status_pages: Annotated[bool, Form()] = False
    public_text: Annotated[str, Form()] = ""

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes."""
        return asdict(self)
