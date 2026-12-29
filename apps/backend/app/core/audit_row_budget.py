"""How much of a tool call's arguments one row of the audit log keeps.

Each string is cut to a length on its own, so a call of many short ones, or of very
many names, still made a row of a MiB, kept for as long as the log is. A row past
`ROW_LENGTH` is kept in part, so that nothing a caller adds hides what the call acted on:

- a list's repeats are left out first, and counted;
- an entry too large to keep whole keeps what names it, and the next is still read;
- what room is left is shared out, so one large value never takes it all;
- where whole entries had to go, the row says how many, and a digest of the list, by
  which a reader proves which list it was.
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

# The most a row keeps of one call's arguments, as JSON: the settings of a hundred or so
# checks, and small enough to mask again at once when the row is opened.
ROW_LENGTH = 64 * 1024
# The name the note stands under among an object's entries; in a list it stands last.
NOT_KEPT = "not_kept"
# Room for that note, and for the brackets around it.
_NOTE_ROOM = 256
# How many levels down a value too large to keep whole is kept in part: a check's
# selector, in an import's list, holds lists of its own.
_LEVELS = 6
# A value this short is kept before a longer one is given any room.
_SHORT = 1024
# What says which check, agent or page an entry is, kept before the rest of it.
_NAMING = frozenset(
    {
        "agent_id",
        "agent_name",
        "check_id",
        "check_name",
        "connection_string",
        "display_name",
        "hostname",
        "id",
        "name",
        "slug",
        "target",
        "url",
    }
)
_NOTE = re.compile(
    r"<not kept: (?:\d+ repeats?|(?:\d+ repeats?; )?\d+ (?:entry|entries), "
    r"\d+ characters(?:; sha256 of the list [0-9a-f]{64})?)>"
)
# The lengths a UUID is written in: bare, with hyphens, in braces, as a URN.
_UUID_LENGTHS = range(32, 46)


def is_not_kept_note(value: object) -> bool:
    """Whether `value` is what a row says it left out."""
    return isinstance(value, str) and _NOTE.fullmatch(value) is not None


def within_row(
    arguments: dict[str, object], *, digest: bool = True
) -> dict[str, object]:
    """`arguments` to at most `ROW_LENGTH` characters of JSON, saying what was left out.
    A row already cut reads back as it is.

    Without `digest` no digest is added: one of a value not masked yet would let a secret
    in it be guessed at.
    """
    if _length(arguments) <= ROW_LENGTH:
        return arguments
    return _Cut(digest).object_in_part(arguments, ROW_LENGTH, _LEVELS)


def list_digest(entries: Iterable[object]) -> str:
    """The digest a row gives of a list: the SHA-256 of its distinct entries, one a line,
    sorted; an id as itself, anything else as JSON with its keys sorted. Of ids it is
    what `LC_ALL=C sort -u ids.txt | sha256sum` prints."""
    lines = sorted({_line(entry) for entry in entries})
    text = "".join(f"{line}\n" for line in lines)
    return sha256(text.encode("utf-8")).hexdigest()


def _length(value: object) -> int:
    return len(json.dumps(value))


def _line(entry: object) -> str:
    """`entry` as one line, the same for every way of writing one id."""
    if isinstance(entry, str) and len(entry) in _UUID_LENGTHS:
        try:
            return str(UUID(entry))
        except ValueError:
            pass  # text of that length
    return json.dumps(entry, sort_keys=True)


def _distinct(value: list[object]) -> list[object]:
    """Each entry of `value` once, where it first stands."""
    first: dict[str, object] = {}
    for item in value:
        first.setdefault(_line(item), item)
    return list(first.values())


def _names_it(name: str, item: object) -> bool:
    return name in _NAMING and not isinstance(item, dict | list)


def _note(sizes: list[int], *, repeats: int = 0, digest: str | None = None) -> str:
    said = []
    if repeats:
        said.append(f"{repeats} {'repeat' if repeats == 1 else 'repeats'}")
    if sizes:
        entries = "entry" if len(sizes) == 1 else "entries"
        said.append(f"{len(sizes)} {entries}, {sum(sizes)} characters")
    if digest:
        said.append(f"sha256 of the list {digest}")
    return f"<not kept: {'; '.join(said)}>"


def _some_of(value: dict[str, object], kept: dict[int, object]) -> dict[str, object]:
    """The entries of `value` in `kept`, by their place, and a note of the others."""
    names = list(value)
    shown = {names[place]: kept[place] for place in sorted(kept)}
    left_out = [
        _length(name) + _length(item) + 4
        for place, (name, item) in enumerate(value.items())
        if place not in kept
    ]
    if left_out:
        name, number = NOT_KEPT, 1
        while name in value:  # an entry of the caller's own
            number += 1
            name = f"{NOT_KEPT} ({number})"
        shown[name] = _note(left_out)
    return shown


@dataclass(frozen=True)
class _Child:
    """One entry of an object or list: its value, the length of what stands around it,
    and whether it names what the object is about."""

    value: object
    around: int
    is_naming: bool = False


@dataclass(frozen=True)
class _Cut:
    """How one row is cut: whether a list that loses entries is given a digest."""

    digest: bool

    def object_in_part(
        self, value: dict[str, object], room: int, levels: int
    ) -> dict[str, object]:
        """As much of `value` as `room` holds, what names it first."""
        children = [
            _Child(item, _length(name) + 4, _names_it(name, item))
            for name, item in value.items()
        ]
        return _some_of(value, self._shared(children, room, levels))

    def _list_in_part(
        self, value: list[object], room: int, levels: int
    ) -> list[object]:
        """As much of `value` as `room` holds, each distinct entry once."""
        distinct = _distinct(value)
        kept = self._shared([_Child(item, 2) for item in distinct], room, levels)
        shown = [kept[place] for place in sorted(kept)]
        left_out = [item for place, item in enumerate(distinct) if place not in kept]
        if left_out or len(distinct) < len(value):
            shown.append(self._list_note(value, distinct, left_out))
        return shown

    def _list_note(
        self, value: list[object], distinct: list[object], left_out: list[object]
    ) -> str:
        return _note(
            [_length(item) + 2 for item in left_out],
            repeats=len(value) - len(distinct),
            digest=list_digest(distinct) if self.digest and left_out else None,
        )

    def _least(self, child: _Child, whole: int) -> object:
        """The least a row says of `child`: all of a short one, what names an object,
        how long a list is; None of a long text, which waits for room."""
        value = child.value
        if child.is_naming or whole <= _SHORT:
            return value
        if isinstance(value, dict):
            naming = {
                place: item
                for place, (name, item) in enumerate(value.items())
                if _names_it(name, item)
            }
            least: object = _some_of(value, naming)
        elif isinstance(value, list):
            distinct = _distinct(value)
            least = [self._list_note(value, distinct, distinct)]
        else:
            return None
        return least if child.around + _length(least) < whole else value

    def _shared(
        self, children: list[_Child], room: int, levels: int
    ) -> dict[int, object]:
        """What of each child `room` holds, by its place: first the least of each, the
        shortest first; then an equal share of what is left for each still cut; then
        whole what still fits."""
        left = room - _NOTE_ROOM
        whole = [child.around + _length(child.value) for child in children]
        kept: dict[int, object] = {}
        used = [0] * len(children)

        # By place last, so entries of one length are kept in the order they were sent.
        least: list[tuple[bool, int, int]] = []
        parts: list[object] = []
        for place, child in enumerate(children):
            part = self._least(child, whole[place])
            parts.append(part)
            if part is not None:
                size = child.around + _length(part)
                least.append((not child.is_naming, size, place))
        for _, size, place in sorted(least):
            if size <= left:
                kept[place], used[place] = parts[place], size
                left -= size

        cut = [place for place in range(len(children)) if used[place] < whole[place]]
        cut.sort(key=whole.__getitem__)
        for number, place in enumerate(cut):
            child = children[place]
            most = used[place] + left // (len(cut) - number)
            if whole[place] <= most:
                part = child.value
            else:
                part = self._in_part(child.value, most - child.around, levels - 1)
            size = child.around + _length(part)
            # A list in part says all its least does and more, in fewer characters
            # when most of it was repeats.
            if part is not None and (size > used[place] or isinstance(part, list)):
                left -= size - used[place]
                kept[place], used[place] = part, size

        for place in cut:
            if 0 < whole[place] - used[place] <= left:
                left -= whole[place] - used[place]
                kept[place], used[place] = children[place].value, whole[place]
        return kept

    def _in_part(self, value: object, room: int, levels: int) -> object:
        """As much of an object or list as `room` holds; None when that is nothing."""
        if levels <= 0 or room <= _NOTE_ROOM:
            return None
        if isinstance(value, dict):
            return self.object_in_part(value, room, levels)
        if isinstance(value, list):
            return self._list_in_part(value, room, levels)
        return None
