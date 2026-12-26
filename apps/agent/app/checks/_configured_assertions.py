"""What a check asserts of its answer, read from its configuration."""

from typing import Any

from app.checks.base import CheckConfigError
from app.shared.check_assertion import parse_assertions, require_assertions_of


def configured_assertions(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The check's `assertions`, or none.

    Raises:
        CheckConfigError: They are not what a check of its type can judge: it fails,
            and is never judged by its status alone.
    """
    named = config.get("assertions")
    if named is None:
        return []
    try:
        assertions = parse_assertions(named)
        require_assertions_of(str(config.get("check_type")), assertions)
    except ValueError as e:
        raise CheckConfigError(str(e)) from e
    return assertions
