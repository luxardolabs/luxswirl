"""The fields the secret form posts."""

import re
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form


@dataclass(kw_only=True)
class StoredSecretFields:
    """The secret form, making one or changing one."""

    name: Annotated[str, Form()] = ""
    secret_value: Annotated[str, Form()] = ""
    description: Annotated[str, Form()] = ""
    origins: Annotated[str, Form()] = ""
    agent_ids: Annotated[list[UUID] | None, Form()] = None
    allow_unverified_tls: Annotated[bool, Form()] = False
    allow_scripts: Annotated[bool, Form()] = False
    editors_may_use: Annotated[bool, Form()] = False
    # What the secret was as the form was opened (`StoredSecretCoreService.shown`).
    drawn: Annotated[str, Form()] = ""

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes, but for what a change leaves out: the
        name, and a value left blank."""
        sent: dict[str, Any] = {
            "description": self.description.strip() or None,
            "origins": [entry for entry in re.split(r"[,\s]+", self.origins) if entry],
            "agent_ids": self.agent_ids or [],
            "allow_unverified_tls": self.allow_unverified_tls,
            "allow_scripts": self.allow_scripts,
            "editors_may_use": self.editors_may_use,
        }
        if self.secret_value:
            sent["secret_value"] = self.secret_value
        return sent
