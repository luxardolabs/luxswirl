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


def _without_a_lost_script(check: Check) -> None:
    """Drop a shared script's name from a check that is linked to none: a rollback wrote
    the script's code into the check and took the link, and the name says nothing now."""
    if check.script_id is None and "script_ref" in (check.check_config or {}):
        check.check_config = {
            key: value
            for key, value in (check.check_config or {}).items()
            if key != "script_ref"
        }


def take_one_script(check: Check, changes: MutableMapping[str, Any]) -> None:
    """Have a change that gives `check` a shared script take its own away, and the
    reverse.

    Raises:
        ValidationException: It takes the shared one away and gives none.
    """
    _without_a_lost_script(check)
    if changes.get("script_ref"):
        changes["script_code"] = None
    elif changes.get("script_code"):
        changes["script_ref"] = None
    elif check.script_ref and "script_ref" in changes:
        raise ValidationException(
            "Send script_code with script_ref null: a synthetic check runs a script"
        )
