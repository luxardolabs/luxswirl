"""A database statement's text, as it may be shown: its shape, and nothing it held.

pg_stat_statements writes `$1` for a constant of an ordinary statement, but keeps every
literal of a utility one: the password in ALTER ROLE, the connection in CREATE
SUBSCRIPTION. So no literal is shown at all, whatever it holds, nor any comment, and what
is left (names, numbers, bare words) goes through `mask_credentials`.
"""

import re

from app.core.credential_mask import mask_credentials

# What PostgreSQL reads as a name's first character, and as one after it.
_FIRST = r"[A-Za-z_\x80-\U0010ffff]"
_NEXT = r"[A-Za-z0-9_\x80-\U0010ffff]"
# Its own tokens, as far as they say where a string starts and ends. A string or a comment
# left open runs to the end, as a cut statement's last one does.
_TOKEN = re.compile(
    rf"""
    (?P<line>--[^\n]*+)
    | (?P<comment>/\*)
    | (?P<name>"(?:[^"]|"")*+(?:"|\Z))
    | (?P<escaped>[eE]'(?:[^'\\]|\\[\s\S]?|'')*+(?:'|\Z))
    | (?P<string>'(?:[^']|'')*+(?:'|\Z))
    # A word may hold a dollar sign, which then opens no string.
    | (?P<word>{_FIRST}(?:{_NEXT}|\$)*+)
    | (?P<tag>\$(?:{_FIRST}{_NEXT}*+)?+\$)
    """,
    re.VERBOSE,
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
_HIDDEN = "'***'"
# `password = $1` holds no password, nor does one whose literal is hidden, and the mask reads
# either as any other value. So its `=` is kept from the mask as a character no name holds.
_NO_VALUE = re.compile(r"=(?=\s?(?:\$\d++(?![\w$])|'\*\*\*'))")
_KEPT = "\x00"


def _comment_end(text: str, start: int) -> int:
    """Where the comment opened at `start` ends: PostgreSQL's nest."""
    depth = 0
    for edge in _COMMENT_EDGE.finditer(text, start):
        depth += 1 if edge[0] == "/*" else -1
        if depth == 0:
            return edge.end()
    return len(text)


def _without_literals(text: str) -> str:
    shown: list[str] = []
    at = 0
    while found := _TOKEN.search(text, at):
        shown.append(text[at : found.start()])
        at = found.end()
        match found.lastgroup:
            case "line":
                shown.append(" ")
            case "comment":
                shown.append(" ")
                at = _comment_end(text, found.start())
            case "escaped":
                shown.append(_HIDDEN)
            case "string":
                shown.append(_HIDDEN)
                # Whether that backslash escapes the quote is a setting of the session
                # that ran it: where the string ends is not known.
                if "\\'" in found[0]:
                    return "".join(shown)
            case "tag":
                shown.append(_HIDDEN)
                closing = text.find(found[0], at)
                at = len(text) if closing < 0 else closing + len(found[0])
            case _:
                shown.append(found[0])
    shown.append(text[at:])
    return "".join(shown)


def shown_statement(text: str) -> str:
    """`text` on one line, with no literal, comment or credential in it."""
    line = " ".join(_without_literals(text).split())
    # PostgreSQL stores no NUL, so none is there already.
    return mask_credentials(_NO_VALUE.sub(_KEPT, line)).replace(_KEPT, "=")
