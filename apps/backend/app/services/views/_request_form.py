"""What the check forms show, and read back, of a check's request, script and secrets."""

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enum_model import UserRole
from app.schemas.auth_schema import AuthedUser
from app.schemas.check_schema import CheckView
from app.services.core.shared_script_core_service import SharedScriptCoreService
from app.services.core.stored_secret_core_service import StoredSecretCoreService


async def request_form_context(
    db: AsyncSession, current_user: AuthedUser, check: CheckView | None = None
) -> dict[str, Any]:
    """The headers of `check` as the form shows them, `Name: value` one a line, the
    secrets the reader may refer to, and, for an admin, the shared scripts and the
    parameters of the check's own."""
    headers = (check.headers if check else None) or {}
    params = check.script_params if check else None
    given = (check.script_secrets if check else None) or []
    is_admin = current_user.role == UserRole.ADMIN
    allowed = await StoredSecretCoreService.names_for_scripts(db) if is_admin else []
    return {
        "script_names": await SharedScriptCoreService.names(db) if is_admin else [],
        "script_params_text": json.dumps(params, indent=2) if params else "",
        # One the script is given and may no longer be is shown too: left out, saving the
        # form would take it away unseen.
        "script_secret_names": sorted({*allowed, *given}) if is_admin else [],
        "script_secrets_withheld": sorted({*given} - {*allowed}) if is_admin else [],
        "headers_text": "\n".join(f"{name}: {text}" for name, text in headers.items()),
        "secret_names": await StoredSecretCoreService.names_for(
            db, actor_is_admin=is_admin
        ),
    }
