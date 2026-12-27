"""The fields the shared script form posts."""

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Form


@dataclass(kw_only=True)
class SharedScriptFields:
    """The shared script form, making one or changing one."""

    name: Annotated[str, Form()] = ""
    script_code: Annotated[str, Form()] = ""
    description: Annotated[str, Form()] = ""
    # What the form showed as it was opened.
    drawn: Annotated[str, Form()] = ""

    def as_dict(self) -> dict[str, Any]:
        """The mapping the view service takes, but for the name. A form posts each line
        break as two characters, which a script never needs."""
        return {
            "script_code": self.script_code.replace("\r\n", "\n"),
            "description": self.description.strip() or None,
        }
