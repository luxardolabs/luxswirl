"""How much of a tool call's arguments one row of the audit log keeps.

Each string is cut to a length on its own, so a call of many short ones, or of very
many names, still made a row of a MiB, kept for as long as the log is. A row past
`ROW_LENGTH` keeps what fits, names included, and says how much it left out.
"""

import json
import re

# The most a row keeps of one call's arguments, as JSON: the settings of a hundred or so
# checks, and small enough to mask again at once when the row is opened.
ROW_LENGTH = 64 * 1024
# The name the note stands under among an object's entries; in a list it stands last.
NOT_KEPT = "not_kept"
# Room for that note, and for the brackets around it.
_NOTE_ROOM = 100
# How many levels down a value too large to keep whole is kept in part.
_LEVELS = 4
_NOTE = re.compile(r"<not kept: \d+ (?:entry|entries), \d+ characters>")


def is_not_kept_note(value: object) -> bool:
    """Whether `value` is what a row says it left out."""
    return isinstance(value, str) and _NOTE.fullmatch(value) is not None


def _length(value: object) -> int:
    return len(json.dumps(value))


def within_row(arguments: dict[str, object]) -> dict[str, object]:
    """`arguments`, masked, to at most `ROW_LENGTH` characters of JSON. Of an object the
    small entries are kept before the large, so one long list hides nothing beside it;
    of a list, the first. A row already cut reads back as it is."""
    if _length(arguments) <= ROW_LENGTH:
        return arguments
    return _object_in_part(arguments, ROW_LENGTH, _LEVELS)


def _object_in_part(
    value: dict[str, object], room: int, levels: int
) -> dict[str, object]:
    names = list(value)
    # Each with its `: ` and `, `.
    sizes = [_length(name) + _length(value[name]) + 4 for name in names]
    order = sorted(range(len(names)), key=sizes.__getitem__)
    left = room - _NOTE_ROOM
    kept: dict[int, object] = {}
    for index in order:
        item = value[names[index]]
        if sizes[index] > left:
            part = _in_part(item, left - _length(names[index]) - 4, levels - 1)
            if part is not None:
                kept[index] = part
            break
        kept[index] = item
        left -= sizes[index]
    shown = {names[index]: kept[index] for index in sorted(kept)}
    if len(kept) < len(names):
        shown[NOT_KEPT] = _note([size for i, size in enumerate(sizes) if i not in kept])
    return shown


def _list_in_part(value: list[object], room: int, levels: int) -> list[object]:
    sizes = [_length(item) + 2 for item in value]
    left = room - _NOTE_ROOM
    kept: list[object] = []
    for item, size in zip(value, sizes, strict=True):
        if size > left:
            part = _in_part(item, left - 2, levels - 1)
            if part is not None:
                kept.append(part)
            break
        kept.append(item)
        left -= size
    if len(kept) < len(value):
        kept.append(_note(sizes[len(kept) :]))
    return kept


def _in_part(value: object, room: int, levels: int) -> object:
    """As much of an object or list as `room` holds; None when that is nothing."""
    if levels <= 0 or room <= _NOTE_ROOM:
        return None
    if isinstance(value, dict):
        return _object_in_part(value, room, levels)
    if isinstance(value, list):
        return _list_in_part(value, room, levels)
    return None


def _note(sizes: list[int]) -> str:
    entries = "entry" if len(sizes) == 1 else "entries"
    return f"<not kept: {len(sizes)} {entries}, {sum(sizes)} characters>"
