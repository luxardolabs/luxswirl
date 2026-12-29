"""A result's error as a role reads it, for each service that serves results."""

from app.core.target_origin import masked_error
from app.models.check_model import Check
from app.models.enum_model import UserRole


def error_as_read(
    error: str | None,
    check: Check,
    role: UserRole,
    *,
    metrics: object,
    error_kind: str | None,
) -> str | None:
    """A result's error (`metrics` and `error_kind` are that result's) of `check`: whole
    for an editor, and for a viewer without what they may not read (`masked_error`)."""
    if role != UserRole.VIEWER:
        return error
    return masked_error(
        error,
        metrics,
        ran_synthetic=check.ran_synthetic,
        configured=(check.target, check.nameserver),
        error_kind=error_kind,
    )


# The longest error an answer about many results quotes: the result holds all of it.
TEXT_LENGTH = 300


def shortened(text: str) -> str:
    """`text` cut to what such an answer quotes."""
    return text if len(text) <= TEXT_LENGTH else text[:TEXT_LENGTH] + "..."
