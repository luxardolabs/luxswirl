"""Shared formatting helpers for MCP tool responses.

Port of LuxWX's `app/mcp/formatting.py` (itself LuxPM's), verbatim but for this
docstring. Every payload is JSON so the calling agent parses rather than scrapes.
"""

import json
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any
from uuid import UUID

from mcp.types import TextContent


def _fallback(value: Any) -> Any:
    """Serialise the types our services return that json doesn't handle natively.

    Order matters. Dataclasses and enums MUST be handled before the `str()` catch-all,
    or a dataclass reaches the agent as its Python repr, which it cannot parse. The
    catch-all stays as a last resort so an unexpected type degrades to a readable
    string instead of failing the whole response.
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if hasattr(value, "model_dump"):  # pydantic
        return value.model_dump(mode="json")
    return str(value)


def text_response(text: str) -> list[TextContent]:
    """Wrap a plain string as an MCP text response."""
    return [TextContent(type="text", text=text)]


def json_response(payload: Any) -> list[TextContent]:
    """Wrap a structured payload as JSON, without the whitespace a person would want:
    the reader is a model, and indentation is about a quarter of a long result."""
    text = json.dumps(payload, separators=(",", ":"), default=_fallback)
    return [TextContent(type="text", text=text)]


def selected_response(payload: Any, fields: frozenset[str] | None) -> list[TextContent]:
    """`payload`, one object, a list of them or a page (its `items`), each object cut
    to `fields`; whole when that is None (`fields_arg` in tools/_base.py)."""
    if fields is None:
        return json_response(payload)
    document = json.loads(json.dumps(payload, default=_fallback))
    if isinstance(document, list):
        return json_response([_cut_to(item, fields) for item in document])
    if isinstance(document.get("items"), list):
        items = [_cut_to(item, fields) for item in document["items"]]
        return json_response({**document, "items": items})
    return json_response(_cut_to(document, fields))


def _cut_to(item: dict[str, Any], fields: frozenset[str]) -> dict[str, Any]:
    return {name: value for name, value in item.items() if name in fields}
