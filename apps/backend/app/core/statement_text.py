"""A database statement's text, as it may be shown: its shape, and nothing it held.

pg_stat_statements puts `$1` for each constant of a statement PostgreSQL plans (SELECT,
INSERT and the like). Every other command it keeps as it was typed, and such a command
takes a value in any form, a bare word included (`SET my.token TO hunter2`). So of those
only the command is shown, by its name here and never by a word of the text.

A planned statement is kept as it was typed too when the figures were dropped, or made room
for, while it ran. So no string, number or comment of one is shown either, and what is left
(names and keywords) goes through `mask_credentials`.
"""

import re

from app.shared.credential_mask import mask_credentials

# What PostgreSQL reads as a name's first character, and as one after it.
_FIRST = r"[A-Za-z_\x80-\U0010ffff]"
_NEXT = r"[A-Za-z0-9_\x80-\U0010ffff]"
_WORD = rf"{_FIRST}(?:{_NEXT}|\$)*+"
# Its own tokens, as far as they say where a string starts and ends. A string or a comment
# left open runs to the end, as a cut statement's last one does.
_TOKEN = re.compile(
    rf"""
    (?P<line>--[^\r\n]*+)
    | (?P<comment>/\*)
    | (?P<name>"(?:[^"]|"")*+(?:"|\Z))
    | (?P<escaped>[eE]'(?:[^'\\]|\\[\s\S]?|'')*+(?:'|\Z))
    | (?P<string>'(?:[^']|'')*+(?:'|\Z))
    # A word may hold a dollar sign, which then opens no string.
    | (?P<word>{_WORD})
    | (?P<placeholder>\$[0-9]++)
    | (?P<tag>\$(?:{_FIRST}{_NEXT}*+)?+\$)
    | (?P<number>[0-9](?:[eE][+-](?=[0-9])|[A-Za-z0-9_.])*+)
    """,
    re.VERBOSE,
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
# What may stand before a word, a comment apart. PostgreSQL's own blanks and no others.
_BLANKS = re.compile(r"[ \t\n\r\f\v]*+")
_LINE_COMMENT = re.compile(r"--[^\r\n]*+")
_A_WORD = re.compile(_WORD)
_HIDDEN = "'***'"
_NUMBER = "***"
# `password = $1` holds no password, nor does one whose value is hidden, and the mask reads
# either as any other value. So its `=` is kept from the mask as a character no name holds.
_NO_VALUE = re.compile(r"=(?=\s?(?:\$[0-9]++(?![\w$])|'?\*\*\*))")
_KEPT = "\x00"

_PLANNED = frozenset(
    ["SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE", "WITH"],
)
# Shown for a command not named here.
OTHER_COMMAND = "(another command)"
# PostgreSQL 14 to 18's other commands by their first word.
_COMMANDS = frozenset(
    [
        "ABORT",
        "ALTER",
        "ANALYZE",
        "ANALYSE",
        "BEGIN",
        "CALL",
        "CHECKPOINT",
        "CLOSE",
        "CLUSTER",
        "COMMENT",
        "COMMIT",
        "COPY",
        "CREATE",
        "DEALLOCATE",
        "DECLARE",
        "DISCARD",
        "DO",
        "DROP",
        "END",
        "EXECUTE",
        "EXPLAIN",
        "FETCH",
        "GRANT",
        "IMPORT",
        "LISTEN",
        "LOAD",
        "LOCK",
        "MOVE",
        "NOTIFY",
        "PREPARE",
        "REASSIGN",
        "REFRESH",
        "REINDEX",
        "RELEASE",
        "RESET",
        "REVOKE",
        "ROLLBACK",
        "SAVEPOINT",
        "SECURITY",
        "SET",
        "SHOW",
        "START",
        "TRUNCATE",
        "UNLISTEN",
        "VACUUM",
    ],
)
# The three that say little alone, and the kinds of object that may follow them.
_OF_AN_OBJECT = frozenset(("ALTER", "CREATE", "DROP"))
_OBJECTS = frozenset(
    (
        "ACCESS METHOD",
        "AGGREGATE",
        "CAST",
        "COLLATION",
        "CONVERSION",
        "DATABASE",
        "DEFAULT PRIVILEGES",
        "DOMAIN",
        "EVENT TRIGGER",
        "EXTENSION",
        "FOREIGN DATA WRAPPER",
        "FOREIGN TABLE",
        "FUNCTION",
        "GROUP",
        "INDEX",
        "LANGUAGE",
        "LARGE OBJECT",
        "MATERIALIZED VIEW",
        "OPERATOR",
        "OPERATOR CLASS",
        "OPERATOR FAMILY",
        "OWNED",
        "POLICY",
        "PROCEDURE",
        "PUBLICATION",
        "ROLE",
        "ROUTINE",
        "RULE",
        "SCHEMA",
        "SEQUENCE",
        "SERVER",
        "STATISTICS",
        "SUBSCRIPTION",
        "SYSTEM",
        "TABLE",
        "TABLESPACE",
        "TEXT SEARCH CONFIGURATION",
        "TEXT SEARCH DICTIONARY",
        "TEXT SEARCH PARSER",
        "TEXT SEARCH TEMPLATE",
        "TRANSFORM",
        "TRIGGER",
        "TYPE",
        "USER",
        "USER MAPPING",
        "VIEW",
    )
)
_LONGEST_OBJECT = 3
# What CREATE takes before the kind of object.
_MODIFIERS = frozenset(
    [
        "OR",
        "REPLACE",
        "GLOBAL",
        "LOCAL",
        "TEMP",
        "TEMPORARY",
        "UNLOGGED",
        "UNIQUE",
        "RECURSIVE",
        "CONSTRAINT",
        "TRUSTED",
        "PROCEDURAL",
        "DEFAULT",
    ],
)
# More than any command's name takes, modifiers and all.
_NAME_WORDS = 8


def _comment_end(text: str, start: int) -> int:
    """Where the comment opened at `start` ends: PostgreSQL's nest."""
    depth = 0
    for edge in _COMMENT_EDGE.finditer(text, start):
        depth += 1 if edge[0] == "/*" else -1
        if depth == 0:
            return edge.end()
    return len(text)


def _word_start(text: str, at: int) -> int:
    """Past the blanks and comments at `at`."""
    while True:
        blanks = _BLANKS.match(text, at)
        at = blanks.end() if blanks else at
        if line := _LINE_COMMENT.match(text, at):
            at = line.end()
        elif text.startswith("/*", at):
            at = _comment_end(text, at)
        else:
            return at


def _first_words(text: str) -> list[str]:
    """The words a statement starts with, in capitals, up to what is no word. A
    bracket before the first one opens a SELECT, and only that."""
    at = _word_start(text, 0)
    while text.startswith("(", at):
        at = _word_start(text, at + 1)
    words: list[str] = []
    while len(words) < _NAME_WORDS and (word := _A_WORD.match(text, at)):
        words.append(word[0].upper())
        at = _word_start(text, word.end())
    return words


def _command(words: list[str]) -> str:
    """A command that is not planned, as it is named here."""
    first = words[0] if words else ""
    if first not in _COMMANDS:
        return OTHER_COMMAND
    if first in _OF_AN_OBJECT:
        after = words[1:]
        # CREATE DEFAULT CONVERSION, but ALTER DEFAULT PRIVILEGES.
        while first == "CREATE" and after and after[0] in _MODIFIERS:
            after = after[1:]
        for length in range(_LONGEST_OBJECT, 0, -1):
            kind = " ".join(after[:length])
            if kind in _OBJECTS:
                return f"{first} {kind}"
    return first


def _without_values(text: str) -> str:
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
            case "number":
                shown.append(_NUMBER)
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
    """A planned statement on one line, with no string, number, comment or credential in
    it; the name of any other command."""
    words = _first_words(text)
    if not words or words[0] not in _PLANNED:
        return _command(words)
    line = " ".join(_without_values(text).split())
    # PostgreSQL stores no NUL, so none is there already.
    return mask_credentials(_NO_VALUE.sub(_KEPT, line)).replace(_KEPT, "=")
