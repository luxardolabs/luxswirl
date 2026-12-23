"""Where a check says it runs: on its own agent, or on those a selector matches."""

from collections.abc import Mapping
from typing import Any

from app.core.exceptions import ValidationException
from app.models.enum_model import AssignmentMode


def require_selector(mode: str | None, selector: Mapping[str, Any] | None) -> None:
    """Refuse a replicate or distribute check that names no agents: nothing would
    run it, and an import refuses it.

    Raises:
        ValidationException: It names none.
    """
    if mode not in (None, AssignmentMode.MANUAL) and not selector:
        raise ValidationException(
            f"A {mode} check needs an agent_selector: the agents it runs on"
        )
