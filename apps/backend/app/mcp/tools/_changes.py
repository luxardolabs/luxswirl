"""The shape of a tool that changes one thing: its id, and `changes`, the body the
admin API's PATCH takes."""

from typing import Any

from pydantic import BaseModel

from app.mcp.tools._base import body_schema
from app.mcp.validators import MCPValidationError, parse_body


def changes_schema(
    id_properties: dict[str, Any], body: type[BaseModel]
) -> dict[str, Any]:
    """The input schema of such a tool. The body's shared definitions sit at the
    schema's root, where its `#/$defs/` references point."""
    changes = body_schema(body)
    definitions = changes.pop("$defs", {})
    return {
        "type": "object",
        "properties": {**id_properties, "changes": changes},
        "required": [*id_properties, "changes"],
        "$defs": definitions,
    }


def changes_arg[T: BaseModel](body: type[T], arguments: dict[str, Any]) -> T:
    """`changes` held to `body`. Left out, it is refused: a client that sent its
    fields beside the id is told so, never answered as if they were changed."""
    if "changes" not in arguments:
        raise MCPValidationError(
            "changes is required: an object holding the fields to change"
        )
    return parse_body(body, arguments["changes"])
