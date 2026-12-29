"""A failed result's kind as a reader who does not hold the check's credentials
is shown it, in place of its error's text.

The agent reports each failure's kind (`CheckFailureKind`) beside the error, which
quotes what the target, its resolver or its database said. The kind is decided
by the agent's code, so its label (`KIND_SHOWN`, which the agent's own webhook is told
too) holds nothing the target sent.
"""

from app.models.enum_model import CheckFailureKind
from app.shared.check_error import KIND_SHOWN

ERROR_TYPE_SHOWN: dict[CheckFailureKind, str] = {
    CheckFailureKind(kind.value): label for kind, label in KIND_SHOWN.items()
}


def stored_kind(value: str | None) -> CheckFailureKind | None:
    """The kind a stored `error_kind` names, or None when it names none in this
    release's vocabulary (a kind a later release added, read after a rollback)."""
    if value is None:
        return None
    try:
        return CheckFailureKind(value)
    except ValueError:
        return None


def shown_error_type(error_kind: str | None) -> str | None:
    """The label of `error_kind` (a stored kind, as the enum or its value), or
    None when it names no kind in the vocabulary."""
    kind = stored_kind(error_kind)
    return None if kind is None else ERROR_TYPE_SHOWN[kind]
