"""The script a synthetic check runs: one of its own, or a shared one it names."""

from collections.abc import Mapping, MutableMapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationException
from app.core.synthetic_guard import SYNTHETIC
from app.core.synthetic_security import script_takes
from app.crud.shared_script_crud import SharedScriptCRUD
from app.models.check_model import Check
from app.schemas.check_schema import CheckUpdate

# Kept in `check_config` beside the settings a request names: how many of `run_check`'s
# parameters the check's own script takes, when more than `page`.
_TAKES = "script_takes"


async def scripted_config(
    db: AsyncSession,
    check_type: str,
    config: Mapping[str, Any] | None,
    script_code: str | None,
) -> tuple[UUID | None, dict[str, Any]]:
    """The shared script a check names, held as it is until the save ends, and its
    `check_config` saying what its own script takes.

    Raises:
        ValidationException: There is no shared script of that name.
    """
    settled = {key: value for key, value in (config or {}).items() if key != _TAKES}
    if check_type != SYNTHETIC:
        return None, settled
    name = settled.get("script_ref")
    if name:
        script = await SharedScriptCRUD.hold_named(db, str(name))
        if script is None:
            raise ValidationException(
                f"There is no shared script named {name}: an admin makes it first"
            )
        return script.id, settled
    takes = script_takes(script_code) if script_code else 1
    return None, settled | ({_TAKES: takes} if takes > 1 else {})


def script_of(changes: CheckUpdate) -> CheckUpdate | None:
    """What `changes` say of a check's script, alone; None when they say nothing."""
    named = changes.model_dump(
        include={"script_code", "script_ref", "script_params", "script_secrets"},
        exclude_unset=True,
    )
    return CheckUpdate(**named) if named else None


def _without_a_lost_script(check: Check) -> dict[str, Any] | None:
    """The settings of a check that names a shared script it is linked to no more,
    without the name; None for any other. A rollback wrote the script's code into the
    check and took the link, or an earlier release gave it a script of its own."""
    config = check.check_config or {}
    if check.script_id is not None or "script_ref" not in config:
        return None
    return {key: value for key, value in config.items() if key != "script_ref"}


async def settle_script(db: AsyncSession, check: Check) -> bool:
    """Have a check that names a lost shared script say what its own takes instead, so
    that every agent able to run it is given it; whether it named one."""
    config = _without_a_lost_script(check)
    if config is None:
        return False
    _, check.check_config = await scripted_config(
        db, SYNTHETIC, config, check.script_code
    )
    return True


def take_one_script(check: Check, changes: MutableMapping[str, Any]) -> None:
    """Have a change that gives `check` a shared script take its own away, and the
    reverse.

    Raises:
        ValidationException: It takes the shared one away and gives none.
    """
    if (config := _without_a_lost_script(check)) is not None:
        check.check_config = config
    if changes.get("script_ref"):
        changes["script_code"] = None
    elif changes.get("script_code"):
        changes["script_ref"] = None
    elif check.script_ref and "script_ref" in changes:
        raise ValidationException(
            "Send script_code with script_ref null: a synthetic check runs a script"
        )
