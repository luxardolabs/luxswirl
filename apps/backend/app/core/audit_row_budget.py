"""How much of a tool call's arguments one row of the audit log keeps.

Each string is cut to a length on its own, so a call of many short ones, or of very
many names, still made a row of a MiB, kept for as long as the log is. A row past
`ROW_LENGTH` is kept in one of the `_FORMS`, the fullest that fits, and a form cuts every
value of the row by the same few limits. So nothing a caller adds takes the room of what
the call acted on: at most it brings the whole row to a barer form, and in each of them

- a list not shown whole says how many entries it had and gives a digest of them all, by
  which a reader proves which list it was; one inside a list with no room for its own is
  covered by the digest of the list around it;
- what the call itself sets, outside any list, keeps its first fields and all that name
  something, and a name is shown whole: no column holds one longer than is kept;
- an entry of a list keeps what names it (its name, id, target), cut to a fixed size;
- repeats go first, and long texts next.
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from hashlib import sha256
from itertools import islice
from uuid import UUID

# The most a row keeps of one call's arguments, in bytes as the column stores them: UTF-8
# text. Worked out from the largest status page a call can write, 500 groups of checks:
# about 212 bytes a group for its name, however it is written, and the count and digest
# of its checks. Past that many entries a list is shown as far as it goes, and proven.
ROW_LENGTH = 128 * 1024
# The name the note stands under among an object's entries; in a list it stands last.
NOT_KEPT = "not_kept"
# How many levels down a row in part is shown: a check's selector, in an import's list,
# holds lists of its own.
_LEVELS = 6
# How many arguments of the call itself, and how many fields of an object among them (an
# update's `changes`), are always shown: more than any tool takes.
_ARGUMENTS = 64
# What says which check, agent or page an entry is, what tells one from another first.
_NAMING = (
    "name",
    "display_name",
    "check_name",
    "agent_name",
    "hostname",
    "slug",
    "id",
    "check_id",
    "agent_id",
    "target",
    "url",
    "connection_string",
)
# A value of an entry's this short (a number, a kind) costs less than saying it is gone.
_SHORT = 16
# What a cut text ends with: how long it was.
_CUT = re.compile(r"\.\.\. <(\d+) characters>\Z")
_CUT_LENGTH = 24
_SAID = (
    r"(?:\d+ repeats?|\d+ (?:entry|entries), \d+ characters"
    r"|parts of \d+ (?:entry|entries)|sha256 [0-9a-f]{32})"
)
_NOTE = re.compile(rf"<not kept: {_SAID}(?:; {_SAID})*>")
# The lengths a UUID is written in: bare, with hyphens, in braces, as a URN.
_UUID_LENGTHS = range(32, 46)
# Text the column stores as it is, a byte a character.
_PLAIN = re.compile(r"[ !#-\[\]-~]*")
# A number JSON writes with a power of ten, which the column writes out.
_POWER = re.compile(r"\de[+-]?\d")
_ALL = 1 << 30


@dataclass(frozen=True)
class _Form:
    """How far each value of a row is cut: the most bytes of a text, and entries of a
    list or object."""

    text: int = _ALL
    # A text that names an entry, one that is an entry itself, and an entry's own name.
    naming: int = _ALL
    # A text that names something outside any list: what the call acts on or sets. Room
    # for the longest there is, 255 characters, each written out in six bytes.
    alone: int = 1536
    # How many levels down such an object shows `_ARGUMENTS` fields whatever is left out.
    shown_levels: int = 2
    # The entries of a list of plain values, and of any list within another's entry.
    plain: int = _ALL
    nested: int = _ALL
    # An object in a list keeps what names it, its lists and what is short.
    is_bare: bool = False
    # ... or only the first thing that names it.
    is_named_only: bool = False
    entries: int = _ALL


# What goes first comes first: repeats, long texts, long lists inside entries, then all
# of an entry but what names it.
_FORMS = (
    _Form(alone=_ALL),
    _Form(text=1024),
    _Form(text=256),
    _Form(text=256, nested=64, plain=2000),
    _Form(text=64, naming=1024, nested=16, plain=2000),
    _Form(text=64, naming=256, nested=0, plain=1000),
    _Form(text=64, naming=64, nested=0, plain=1000, is_bare=True),
    _Form(text=64, naming=64, nested=0, plain=1000, is_named_only=True),
)
# What always fits, for a call of more long names than any tool takes.
_LEAST = replace(_FORMS[-1], alone=64, shown_levels=1)


def is_not_kept_note(value: object) -> bool:
    """Whether `value` is what a row says it left out."""
    return isinstance(value, str) and _NOTE.fullmatch(value) is not None


def split_cut(text: str) -> tuple[str, str]:
    """`text` without the note that it was cut, and that note; an empty note when it
    was not."""
    found = _CUT.search(text[-64:])
    return (text, "") if found is None else (text[: -len(found[0])], found[0])


def within_row(
    arguments: dict[str, object], *, digest: bool = True
) -> dict[str, object]:
    """`arguments` to at most `ROW_LENGTH` bytes as stored, saying what was left out. A
    row already cut reads back as it is.

    Without `digest`, for values not masked yet, none is added, since it would let a
    secret among them be guessed at, and no text is cut inside a word, since half a
    secret no longer reads as one.
    """
    if _length(arguments) <= ROW_LENGTH:
        return arguments
    read = _Read()
    for form in _FORMS:
        kept = _in_form(arguments, form, read, digest)
        if kept is not None:
            return kept
    # Still too long in the barest: as many entries of each list as fit, or nearly.
    barest = _FORMS[-1]
    best = _in_form(arguments, replace(barest, entries=0), read, digest)
    if best is None:
        barest = _LEAST
        best = _in_form(arguments, replace(barest, entries=0), read, digest) or {}
    fewest, most = 0, ROW_LENGTH
    while most - fewest > fewest // 32:
        entries = (fewest + most + 1) // 2
        kept = _in_form(arguments, replace(barest, entries=entries), read, digest)
        if kept is None:
            most = entries - 1
        else:
            fewest, best = entries, kept
    return best


def list_digest(entries: Iterable[object]) -> str:
    """The digest a row gives of a list: the first 32 digits of the SHA-256 of its
    distinct entries, one a line, sorted; an id as itself, anything else as JSON with its
    keys sorted. Of ids it is what `LC_ALL=C sort -u ids.txt | sha256sum` begins with."""
    return _digest({_line(entry) for entry in entries})


def _digest(lines: Iterable[str]) -> str:
    text = "".join(f"{line}\n" for line in sorted(lines))
    return sha256(text.encode("utf-8")).hexdigest()[:32]


def _length(value: object) -> int:
    """The bytes the column takes for `value`: JSON as PostgreSQL writes it out, every
    character as itself and every number in full."""
    if isinstance(value, str) and _PLAIN.fullmatch(value):
        return len(value) + 2
    if isinstance(value, int):
        return len(json.dumps(value))
    text = json.dumps(value, ensure_ascii=False)
    if _POWER.search(text) is None:
        return len(text.encode("utf-8"))
    if isinstance(value, float):
        return len(format(Decimal(repr(value)), "f"))
    if isinstance(value, dict):
        return 2 + sum(_length(k) + _length(v) + 4 for k, v in value.items())
    if isinstance(value, list):
        return 2 + sum(_length(item) + 2 for item in value)
    return len(text.encode("utf-8"))


def _line(entry: object) -> str:
    """`entry` as one line, the same for every way of writing one id."""
    if isinstance(entry, str) and len(entry) in _UUID_LENGTHS:
        try:
            return str(UUID(entry))
        except ValueError:
            pass  # text of that length
    return json.dumps(entry, sort_keys=True)


@dataclass(frozen=True)
class _Distinct:
    """Each entry of a list once, where it first stands, by its line; and how many
    entries there were."""

    first: dict[str, object]
    sent: int


class _Read:
    """What the forms ask of each list and object of one row, read once however many
    are tried."""

    def __init__(self) -> None:
        self._read: dict[int, _Distinct] = {}
        self._digests: dict[int, str] = {}
        self._sizes: dict[int, dict[str, int]] = {}

    def sizes(self, value: list[object] | dict[str, object]) -> dict[str, int]:
        """The length of each field of an object by its name, or of each distinct entry
        of a list by its line."""
        found = self._sizes.get(id(value))
        if found is None:
            if isinstance(value, list):
                entries = self.once(value).first.items()
                found = {line: _length(item) + 2 for line, item in entries}
            else:
                found = {n: _length(n) + _length(i) + 4 for n, i in value.items()}
            self._sizes[id(value)] = found
        return found

    def once(self, value: list[object]) -> _Distinct:
        found = self._read.get(id(value))
        if found is None:
            first: dict[str, object] = {}
            for item in value:
                first.setdefault(_line(item), item)
            found = self._read[id(value)] = _Distinct(first, len(value))
        return found

    def digest(self, value: list[object] | dict[str, object]) -> str:
        found = self._digests.get(id(value))
        if found is None:
            lines = (
                self.once(value).first if isinstance(value, list) else [_line(value)]
            )
            found = self._digests[id(value)] = _digest(lines)
        return found


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _note(
    left_out: tuple[int, int], *, repeats: int = 0, in_part: int = 0, digest: str = ""
) -> str:
    """What a row says of entries it leaves out (how many, and their length), of
    repeats, and of entries it shows in part."""
    said = []
    if repeats:
        said.append(_count(repeats, "repeat", "repeats"))
    number, length = left_out
    if number:
        entries = _count(number, "entry", "entries")
        said.append(f"{entries}, {length} characters")
    if in_part:
        said.append(f"parts of {_count(in_part, 'entry', 'entries')}")
    if digest:
        said.append(f"sha256 {digest}")
    return f"<not kept: {'; '.join(said)}>"


class _TooLong(Exception):
    """The row does not fit in the form tried."""


def _in_form(
    arguments: dict[str, object], form: _Form, read: _Read, digest: bool
) -> dict[str, object] | None:
    """`arguments` in `form`, or None when that is longer than a row."""
    try:
        kept = _Cut(form, read, digest).arguments(arguments)
    except _TooLong:
        return None
    return kept if _length(kept) <= ROW_LENGTH else None


class _Cut:
    """One row being written in one form. It stops as soon as the row is too long, so a
    form that does not fit costs no more than one that does."""

    def __init__(self, form: _Form, read: _Read, digest: bool) -> None:
        self._form = form
        self._read = read
        self._digest = digest
        self._left = ROW_LENGTH

    def arguments(self, value: dict[str, object]) -> dict[str, object]:
        kept, _ = self._object(value, 1)
        return kept

    def _spend(self, value: object) -> None:
        self._left -= _length(value)
        if self._left < 0:
            raise _TooLong

    def _require_room_for(self, entries: int) -> None:
        """Give up before the first of more entries than could fit, at three bytes
        each."""
        if entries * 3 > self._left:
            raise _TooLong

    def _value(
        self, value: object, level: int, *, names: bool, in_list: bool
    ) -> tuple[object, bool]:
        """`value` as the form keeps it, and whether that says all of it but repeats."""
        if isinstance(value, dict):
            if in_list:
                return self._entry(value, level)
            return self._object(value, level)
        if isinstance(value, list):
            return self._list(value, level, in_list=in_list)
        limit = self._form.text
        if names:
            limit = self._form.naming if in_list else self._form.alone
        shown = self._text(value, limit)
        self._spend(shown)
        return shown, shown == value

    def _text(self, value: object, limit: int) -> object:
        """A text, or a number of very many digits, to about `limit` bytes."""
        if _length(value) <= limit + _CUT_LENGTH:
            return value
        text = value if isinstance(value, str) else json.dumps(value)
        stem, note = split_cut(text)
        kept = ""
        room = limit
        for place, character in enumerate(stem[:limit]):
            room -= _length(character) - 2
            if room < 0:
                kept = stem[:place]
                break
        else:
            kept = stem[:limit]
        if not self._digest:
            words = kept.rsplit(None, 1)
            kept = words[0] if len(words) == 2 else ""
        return kept.rstrip(" :/.,@[*") + (note or f"... <{len(text)} characters>")

    def _object(
        self, value: dict[str, object], level: int
    ) -> tuple[dict[str, object], bool]:
        """An object that no list holds: every field, in part."""
        names: list[str] = []
        if level <= self._form.shown_levels:
            most = max(self._form.entries, _ARGUMENTS)
            names = [n for n in islice(value, most) if self._is_name(n)]
            names += [n for n in _NAMING if n in value and n not in names]
        elif level <= _LEVELS:
            names = [n for n in islice(value, self._form.entries) if self._is_name(n)]
        return self._fields(value, names, level, in_list=False)

    def _entry(
        self, value: dict[str, object], level: int
    ) -> tuple[dict[str, object], bool]:
        """An object a list holds, whose digest stands for what the form drops of it."""
        form = self._form
        names = [n for n in value if self._is_name(n)] if level <= _LEVELS else []
        if form.is_named_only:
            naming = (
                n for n in _NAMING if not isinstance(value.get(n), dict | list | None)
            )
            names = list(islice(naming, 1))
        elif form.is_bare:
            names = [
                name
                for name in names
                if name in _NAMING
                or isinstance(value[name], dict | list)
                or _length(value[name]) <= _SHORT
            ]
        return self._fields(value, names, level, in_list=True)

    def _is_name(self, name: str) -> bool:
        """Whether a field's name is short enough for the form to show it."""
        return len(name) <= self._form.naming and (
            _length(name) <= self._form.naming + _CUT_LENGTH
        )

    def _fields(
        self, value: dict[str, object], names: list[str], level: int, *, in_list: bool
    ) -> tuple[dict[str, object], bool]:
        """The fields `names` of `value`, a note of the others, and whether that says
        all of it but repeats."""
        self._require_room_for(len(names))
        shown: dict[str, object] = {}
        is_whole = len(names) == len(value)
        for name in names:
            self._spend(name)
            shown[name], is_all = self._value(
                value[name], level + 1, names=name in _NAMING, in_list=in_list
            )
            is_whole = is_whole and is_all
        if len(names) < len(value):
            under, number = NOT_KEPT, 1
            while under in value:  # an entry of the caller's own
                number += 1
                under = f"{NOT_KEPT} ({number})"
            sizes = self._read.sizes(value)
            left = sum(sizes.values()) - sum(sizes[name] for name in names)
            # The digest of the list around it proves an entry.
            digest = self._digest and not in_list
            note = _note(
                (len(value) - len(names), left),
                digest=self._read.digest(value) if digest else "",
            )
            self._spend(note)
            shown[under] = note
        return shown, is_whole

    def _list(
        self, value: list[object], level: int, *, in_list: bool
    ) -> tuple[list[object], bool]:
        """Each distinct entry once, as many as the form keeps, and whether that says
        all the list did but its repeats."""
        distinct = self._read.once(value)
        number = len(distinct.first)
        most = self._form.entries if level <= _LEVELS else 0
        if in_list:
            most = min(most, self._form.nested)
        items = list(islice(distinct.first.values(), most))
        if not any(isinstance(item, dict | list) for item in items):
            items = items[: self._form.plain]
        self._require_room_for(len(items))
        shown: list[object] = []
        in_part = 0
        for item in items:
            kept, is_whole = self._value(item, level + 1, names=True, in_list=True)
            shown.append(kept)
            in_part += not is_whole
        repeats = distinct.sent - number
        left_out = (0, 0)
        if len(items) < number:
            sizes = self._read.sizes(value).values()
            left_out = (number - len(items), sum(islice(sizes, len(items), None)))
        is_whole = not in_part and len(items) == number
        if repeats or not is_whole:
            digest = "" if is_whole or not self._digest else self._read.digest(value)
            note = _note(left_out, repeats=repeats, in_part=in_part, digest=digest)
            self._spend(note)
            shown.append(note)
        return shown, is_whole
