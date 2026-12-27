"""What a save of a check does with stored secrets, as it is judged and recorded."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.core.secret_use import SecretUse, secret_uses
from app.models.enum_model import CheckType

if TYPE_CHECKING:
    from app.models.check_model import Check


def _one_line_break(value: object) -> object:
    """`value` with each line break written one way, at any depth."""
    if isinstance(value, str):
        return value.replace("\r\n", "\n").replace("\r", "\n")
    if isinstance(value, Mapping):
        return {key: _one_line_break(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_one_line_break(item) for item in value]
    return value


@dataclass(frozen=True)
class CheckUse:
    """What decides how a check uses a secret: everything the target is sent, and what
    is told of its answer."""

    check_type: CheckType
    target: str
    config: Mapping[str, Any] = field(default_factory=dict)
    script_code: str | None = None

    @classmethod
    def of(cls, check: Check) -> CheckUse:
        """A stored check's."""
        return cls(
            check_type=check.check_type,
            target=check.target,
            config=dict(check.check_config or {}),
            script_code=check.script_code,
        )

    def sends_as(self, other: CheckUse) -> bool:
        """Whether both use a secret alike. A form posts each line break of a text as
        two characters, which changes nothing of what the text says."""
        return _one_line_break(asdict(self)) == _one_line_break(asdict(other))

    def uses(self) -> tuple[SecretUse, ...]:
        """Raises ValueError as `secret_uses` does."""
        return secret_uses(self.check_type, self.target, self.config)


@dataclass(frozen=True)
class JudgedUse:
    """What a save records: each secret the check refers to by id, and whether an admin
    set its use. None: the check's record stays as it is."""

    references: Mapping[UUID, bool] | None = None
