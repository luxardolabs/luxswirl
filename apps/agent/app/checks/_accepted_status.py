"""Which HTTP statuses a check passes on, read from its configuration."""

from typing import Any

from app.checks.base import CheckConfigError
from app.shared.accepted_status import AcceptedStatuses


def accepted_statuses(config: dict[str, Any]) -> AcceptedStatuses:
    """The statuses the check names in `accepted_statuses`, else its one
    `expected_status`, else 200.

    Raises:
        CheckConfigError: They name no status code or class.
    """
    named = config.get("accepted_statuses")
    if named is None:
        named = config.get("expected_status", 200)
        named = named if isinstance(named, list) else [named]
    try:
        return AcceptedStatuses.parse(named)
    except ValueError as e:
        raise CheckConfigError(str(e)) from e
