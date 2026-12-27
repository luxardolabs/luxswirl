"""What a save of a check does with stored secrets, as it is judged and recorded."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.core.secret_use import SecretUse, secret_uses

if TYPE_CHECKING:
    from app.models.check_model import Check


@dataclass(frozen=True)
class CheckUse:
    """What decides how a check uses a secret: everything the target is sent, and what
    is told of its answer."""

    check_type: str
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

    def uses(self) -> tuple[SecretUse, ...]:
        """Raises ValueError as `secret_uses` does."""
        return secret_uses(self.check_type, self.config)


@dataclass(frozen=True)
class JudgedUse:
    """What a save records: each secret the check refers to by id, and whether an admin
    set its use. None: the check's record stays as it is."""

    references: Mapping[UUID, bool] | None = None
