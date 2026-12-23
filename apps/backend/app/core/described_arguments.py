"""What of a tool call's arguments the tool's input schema names.

A client that misnames an argument, or sends a provider's fields beside `config`
instead of inside it, puts a value where nothing says what it is: whether it holds a
credential cannot be told from its name. Such a value is replaced by its size, so the
audit log shows the slip and never the value.
"""

import re
from collections.abc import Iterator, Mapping
from typing import Any

_TYPES: tuple[tuple[str, type | tuple[type, ...]], ...] = (
    ("string", str),
    ("object", dict),
    ("array", list),
)
_SIZE_ALONE = re.compile(r"<not an argument of the tool: \d+ (?:characters|entries)>")
_OF_ONE = "<not an argument of the tool: a number or flag>"

type Schema = Mapping[str, Any]


def is_size_alone(value: object) -> bool:
    """Whether `value` is what an argument the schema does not name was replaced by."""
    return isinstance(value, str) and (
        value == _OF_ONE or _SIZE_ALONE.fullmatch(value) is not None
    )


def _size_alone(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, str):
        return f"<not an argument of the tool: {len(value)} characters>"
    if isinstance(value, dict | list):
        return f"<not an argument of the tool: {len(value)} entries>"
    return _OF_ONE


def described_arguments(arguments: dict[str, Any], schema: Schema) -> dict[str, Any]:
    """`arguments` with each value `schema` does not name, at any level it describes,
    replaced by its size: one under a name the tool does not have, and one that is no
    form of its argument (a list sent as text, an object where text belongs)."""
    named = _names(schema, schema)
    return {
        key: _described(value, named[key], schema)
        if key in named
        else _size_alone(value)
        for key, value in arguments.items()
    }


def _forms(schema: object, root: Schema) -> Iterator[Schema]:
    """Every form a value of `schema` may take, its references followed."""
    if not isinstance(schema, Mapping):
        return
    reference = schema.get("$ref")
    if isinstance(reference, str):
        found: object = root
        for part in reference.removeprefix("#/").split("/"):
            found = found.get(part) if isinstance(found, Mapping) else None
        yield from _forms(found, root)
        return
    parts = [
        part for name in ("anyOf", "oneOf", "allOf") for part in schema.get(name, ())
    ]
    for part in parts:
        yield from _forms(part, root)
    if not parts or "properties" in schema:
        yield schema


def _names(schema: object, root: Schema) -> dict[str, list[object]]:
    """The names an object of `schema` has, each with what may stand under it."""
    named: dict[str, list[object]] = {}
    for form in _forms(schema, root):
        for name, value in form.get("properties", {}).items():
            named.setdefault(name, []).append(value)
    return named


def _accepts(form: Schema, kind: str) -> bool:
    """Whether a value of the JSON type `kind` can be this form; one that names no type
    takes any."""
    types = form.get("type")
    return types is None or kind == types or (isinstance(types, list) and kind in types)


def _described(value: object, schemas: list[object], root: Schema) -> object:
    kind = next((name for name, of in _TYPES if isinstance(value, of)), None)
    if kind is None:
        return value  # a number, a flag or null, under a name the tool has
    forms = [
        form
        for schema in schemas
        for form in _forms(schema, root)
        if _accepts(form, kind)
    ]
    if not forms:
        return _size_alone(value)
    if isinstance(value, dict):
        # An object any of whose forms takes any name is not described further.
        if not all("properties" in form for form in forms):
            return value
        named: dict[str, list[object]] = {}
        for form in forms:
            for name, under in form["properties"].items():
                named.setdefault(name, []).append(under)
        return {
            key: _described(item, named[key], root)
            if key in named
            else _size_alone(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        items = [form["items"] for form in forms if "items" in form]
        if len(items) == len(forms):
            return [_described(item, items, root) for item in value]
    return value
