"""What of a tool call's arguments the tool's input schema names.

A client that misnames an argument, or sends a provider's fields beside `config`
instead of inside it, puts a value where nothing says what it is: whether it holds a
credential cannot be told from its name. Such a value is replaced by its size, so the
audit log shows the slip and never the value.
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from app.shared.own_credential import mask_own_credentials

_TYPES: tuple[tuple[str, type | tuple[type, ...]], ...] = (
    ("string", str),
    ("object", dict),
    ("array", list),
)
_SIZE_ALONE = re.compile(r"<not an argument of the tool: \d+ (?:characters|entries)>")
_OF_ONE = "<not an argument of the tool: a number or flag>"
# What an argument's name looks like. Anything else in its place is a value.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,99}")
# How much of a longer unknown tool's name is shown.
_NAME_SHOWN = 100

type Schema = Mapping[str, Any]


def is_size_alone(value: object) -> bool:
    """Whether `value` is what an argument the schema does not name was replaced by."""
    return isinstance(value, str) and (
        value == _OF_ONE or _SIZE_ALONE.fullmatch(value) is not None
    )


def shown_name(name: str) -> str:
    """A name the tool does not have, as a refusal and the audit log show it: whole when
    it is one, by its length alone when it is a value put in a name's place."""
    return name if _NAME.fullmatch(name) else f"<a name of {len(name)} characters>"


def unknown_name(name: str) -> str:
    """A tool or prompt this server does not have, as its refusal and the audit log name
    it: cut to `_NAME_SHOWN`, and by its length alone when it is no name or holds one of
    LuxSwirl's own credentials."""
    kept = name[:_NAME_SHOWN]
    if not _NAME.fullmatch(kept) or mask_own_credentials(name) != name:
        return f"<a name of {len(name)} characters>"
    return kept if kept == name else f"{kept}... <{len(name)} characters>"


def _by_name(described: Iterable[tuple[str, bool, object]]) -> dict[str, object]:
    """Each (name, whether the tool has it, value) under its shown name, numbered
    when an earlier one is shown alike."""
    kept: dict[str, object] = {}
    # How far each shown name is numbered: a call can hold very many shown alike.
    counts: dict[str, int] = {}
    for name, is_named, value in described:
        shown = first = name if is_named else shown_name(name)
        while shown in kept:
            counts[first] = counts.get(first, 1) + 1
            shown = f"{first} ({counts[first]})"
        kept[shown] = value
    return kept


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
    return _by_name(
        (key, True, _described(value, named[key], schema))
        if key in named
        else (key, False, _size_alone(value))
        for key, value in arguments.items()
    )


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
        return _by_name(
            (key, True, _described(item, named[key], root))
            if key in named
            else (str(key), False, _size_alone(item))
            for key, item in value.items()
        )
    if isinstance(value, list):
        items = [form["items"] for form in forms if "items" in form]
        if len(items) == len(forms):
            return [_described(item, items, root) for item in value]
    return value
