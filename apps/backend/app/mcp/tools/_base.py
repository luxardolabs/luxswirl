"""What every MCP tool module shares: the caller, typed errors, argument helpers.

Handlers are thin wrappers over the admin API's own core services, so a tool does
exactly what its admin-API route does, under the same rules: no business logic
lives here. TRANSACTIONS: handlers are request-scoped CONSUMERS and never commit;
the MCP auth middleware owns the transaction.
"""

from enum import StrEnum
from typing import Any

from mcp.types import ToolAnnotations
from pydantic import BaseModel

from app.core.query_params import empty_to_none
from app.mcp.context import get_principal
from app.mcp.validators import MCPValidationError, validate_int_range
from app.schemas.admin_page_schema import MAX_PAGE
from app.schemas.api_token_schema import ApiPrincipal
from app.schemas.base_schema import refuse_search_controls

# For every tool that gives a check's results.
WHICH_ERROR_TO_READ = (
    "Of a failed result, read error_kind, what kind of failure it was; error_type is one "
    "of six broad categories kept for older releases, and can say unknown_error or "
    "timeout_error where the kind says more. With error_kind null, read error."
)


class ToolError(Exception):
    """A tool failed in a way the agent should see as a plain message."""


def principal() -> ApiPrincipal:
    """The caller: the token's user, role and scopes, bound by the auth middleware."""
    caller = get_principal()
    if caller is None:
        raise RuntimeError("principal missing from MCP context")
    return caller


def page_args(arguments: dict[str, Any]) -> tuple[int, int]:
    """(page, per_page), within the admin API's own bounds."""
    page = validate_int_range(
        arguments.get("page"), "page", default=1, minimum=1, maximum=MAX_PAGE
    )
    per_page = validate_int_range(
        arguments.get("per_page"), "per_page", default=50, minimum=1, maximum=200
    )
    return page, per_page


def choice[E: StrEnum](value: Any, enum: type[E], field_name: str) -> E | None:
    """One of `enum`'s values, or None when absent or blank; a bad one names the
    valid ones."""
    value = empty_to_none(value)
    if value is None:
        return None
    try:
        return enum(value)
    except ValueError:
        valid = ", ".join(member.value for member in enum)
        raise MCPValidationError(
            f"Invalid {field_name}: {value!r}. Must be one of: {valid}"
        ) from None


def text_arg(value: Any, field_name: str, *, max_length: int) -> str | None:
    """A one-line free-text argument, at most `max_length` characters, with no
    control character (`refuse_search_controls`): the admin route's own bounds
    (`SearchFilter`, `TagFilter`), a blank one being none there too."""
    value = empty_to_none(value)
    if value is None:
        return None
    if not isinstance(value, str):
        raise MCPValidationError(f"{field_name} must be a string")
    if len(value) > max_length:
        raise MCPValidationError(
            f"{field_name} is at most {max_length} characters, got {len(value)}"
        )
    try:
        return refuse_search_controls(value)
    except ValueError as e:
        raise MCPValidationError(f"{field_name} {e}") from None


def required_text(value: Any, field_name: str, *, max_length: int) -> str:
    """A one-line text argument the tool cannot go without."""
    text = text_arg(value, field_name, max_length=max_length)
    if text is None:
        raise MCPValidationError(f"{field_name} is required")
    return text


def bool_arg(value: Any, field_name: str, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise MCPValidationError(f"{field_name} must be true or false")
    return value


def optional_bool_arg(value: Any, field_name: str) -> bool | None:
    return None if value is None else bool_arg(value, field_name, default=False)


def body_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """The JSON Schema of an admin-API body, as a tool's input schema or part of one.

    Every `$ref` is replaced by what it names: a reference is read from the root of the
    whole document, so one left in a body nested under a property would name nothing.
    """
    return inlined_schema(schema.model_json_schema())


def inlined_schema(document: dict[str, Any]) -> dict[str, Any]:
    """A whole JSON Schema `document`, each of its references replaced as `body_schema`
    says."""
    definitions = document.pop("$defs", {})
    inlined: dict[str, Any] = _inlined(document, definitions)
    return inlined


def _inlined(node: Any, defs: dict[str, Any]) -> Any:
    """`node` with each `$ref` into `defs` replaced by the schema it names."""
    if isinstance(node, list):
        return [_inlined(item, defs) for item in node]
    if not isinstance(node, dict):
        return node
    whole = {key: _inlined(value, defs) for key, value in node.items() if key != "$ref"}
    if isinstance(node.get("$ref"), str):
        return {**_inlined(defs[node["$ref"].rpartition("/")[2]], defs), **whole}
    if isinstance(whole.get("discriminator"), dict):
        whole["discriminator"].pop("mapping", None)  # its values are references too
    return whole


def fields_property(schema: type[BaseModel]) -> dict[str, Any]:
    """The `fields` argument of a tool that returns `schema` objects: which of their
    fields to return. Read it with `fields_arg` and answer with `selected_response`."""
    return {
        "fields": {
            "type": "array",
            "items": {"type": "string", "enum": list(schema.model_fields)},
            "description": (
                "Return only these fields of each object, and its id. All of them "
                "when absent, which is long: name the ones you will read."
            ),
        }
    }


def fields_arg(
    arguments: dict[str, Any], schema: type[BaseModel]
) -> frozenset[str] | None:
    """The fields of `schema` the caller asked for, `id` always with them, or None for
    all; one `schema` does not have is refused, naming those it does."""
    value = arguments.get("fields")
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(f, str) for f in value):
        raise MCPValidationError("fields must be a list of field names")
    unknown = sorted(set(value) - set(schema.model_fields))
    if unknown:
        raise MCPValidationError(
            f"Unknown fields: {', '.join(unknown)}. "
            f"Must be among: {', '.join(schema.model_fields)}"
        )
    return frozenset({"id", *value})


def without(arguments: dict[str, Any], *names: str) -> dict[str, Any]:
    """`arguments` without the tool's own, leaving its route's body."""
    return {key: value for key, value in arguments.items() if key not in names}


# On every tool that removes something, ends access or replaces a secret: an MCP client
# asks its person before it calls one. It is a hint to the client, never the gate, which
# is the registry's.
DESTRUCTIVE = ToolAnnotations(destructiveHint=True)

PAGE_PROPERTIES: dict[str, Any] = {
    "page": {"type": "integer", "description": "Page number, from 1. Defaults to 1."},
    "per_page": {
        "type": "integer",
        "description": "Rows per page, 1-200. Defaults to 50.",
    },
}
