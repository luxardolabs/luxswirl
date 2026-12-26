"""Credentials masked out of what a job sends as it fails: a log, of any shape.

`mask_credentials` knows a secret by the `name=value` it sits in, and the log redactor
by the forms our own logs take. A job's log is somebody else's: it also holds YAML,
JSON, HTTP headers, command lines and whole private keys. A form not known here is
kept, as `credential_mask` says of its own list.

Each line is masked by itself, as each is an entry of the log: the masks read their text
as one value, and one line's secret must not hide the reason on the next.
"""

import re

from app.core.credential_mask import mask_credentials, names_a_secret
from app.shared.log_redaction import scrub_text

_MASK = "***"

_KEY_NAME = r"[^-\n]{0,40}PRIVATE KEY[^-\n]{0,20}"
_KEY_BLOCK = re.compile(
    rf"-----BEGIN {_KEY_NAME}-----.*?(?:-----END {_KEY_NAME}-----|\Z)", re.DOTALL
)
_KEY_END = re.compile(rf"-----END {_KEY_NAME}-----")
# A whole line of a key: base64 to its end. Its last one can be any length.
_KEY_LINE = re.compile(r"[A-Za-z0-9+/=]{60}\Z")
# What a cut leaves of one, as the first line there is.
_CUT_KEY_LINE = re.compile(r"[A-Za-z0-9+/=]+")

# Tokens told by how their issuer writes them, whatever stands beside them.
_ISSUED = re.compile(
    r"\b(?:(?:gh[pousr]_|github_pat_|glpat-|xox[abeoprs]-|[sr]k_live_)[\w-]{10,}+"
    r"|eyJ[\w-]{5,}+\.[\w-]++\.[\w-]*+)"
)

# `name: value`, the name quoted (JSON, a quote in a JSON string escaped) or bare (YAML,
# a header). A bare one is followed by a space, or a host and its port would be one, and
# is no part of a path.
_NAMED = re.compile(
    r"(?P<quote>\\?[\"'])(?P<quoted>[^\"'\\\n]{1,256}+)(?P=quote)\s*+:\s*+"
    r"|(?<![\w.%/\\-])(?P<bare>[\w.%\[\]-]{1,256}+)\s?:(?=[\s\"'])\s*+"
)
_QUOTED_VALUE = re.compile(
    r"\\\"(?:(?!\\\").)*+(?:\\\")?" r'|"(?:\\.|[^"\\])*+"?' r"|'(?:\\.|[^'\\])*+'?"
)
_JSON_FIGURE = re.compile(r"[^\s,}\]\[{]++")
# Bare, these name a part of a system, or count something, more often than a secret.
_PARTS = frozenset({"auth", "session", "keys"})
# `--password value`.
_FLAG = re.compile(r"(?<!\S)(--?)([A-Za-z][\w-]*+)(\s++)(?!-)(\S++)")
# YAML whose value is the lines after it.
_BLOCK_VALUE = re.compile(r"[|>][+-]?\s*\Z")


def _without_keys(text: str) -> str:
    """`text` with each private key hidden: whole, from its start when its end is not
    there, and up to its end when its start was cut off."""
    lines = _KEY_BLOCK.sub(_MASK, text).split("\n")
    for number, line in enumerate(lines):
        if not (end := _KEY_END.search(line)):
            continue
        lines[number] = _MASK + line[end.end() :]
        before = number - 1
        if before >= 0:
            lines[before] = _MASK
        while (before := before - 1) >= 0 and _KEY_LINE.search(lines[before]):
            lines[before] = _MASK
        if before == 0 and _CUT_KEY_LINE.fullmatch(lines[0]):
            lines[0] = _MASK
    return "\n".join(lines)


def _is_secret(name: re.Match[str]) -> bool:
    if quoted := name["quoted"]:
        return names_a_secret(quoted)
    # The last of `spring.datasource.password`; `auth.example.com` is a host.
    word = name["bare"].rpartition(".")[2]
    return word.lower() not in _PARTS and names_a_secret(word)


def _value_end(line: str, name: re.Match[str]) -> int:
    """Where the value after `name` ends: a quoted one at its quote, a figure in JSON
    where it does, and any other with the line."""
    value = _QUOTED_VALUE.match(line, name.end())
    if value is None and name["quoted"]:
        value = _JSON_FIGURE.match(line, name.end())
    return value.end() if value else len(line)


def _named_masked(line: str) -> tuple[str, bool]:
    """`line` with the value after each name of a secret masked, and whether that value
    is on the next lines instead."""
    kept: list[str] = []
    at = 0
    while name := _NAMED.search(line, at):
        kept.append(line[at : name.end()])
        at = name.end()
        if not _is_secret(name):
            continue
        rest = line[at:]
        if _BLOCK_VALUE.match(rest) or (name["quoted"] and not rest):
            return "".join(kept) + rest, True
        if rest:
            kept.append(_MASK)
            at = _value_end(line, name)
    return "".join(kept) + line[at:], False


def _flag_masked(flag: re.Match[str]) -> str:
    dashes, name, space, _ = flag.groups()
    return f"{dashes}{name}{space}{_MASK}" if names_a_secret(name) else flag[0]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def mask_log(text: str) -> str:
    """`text`, a log, with every credential masked that this module knows a form of."""
    masked: list[str] = []
    # How far in the line is whose secret is on the lines after it, further in.
    above: int | None = None
    for line in _without_keys(text).split("\n"):
        if above is not None and (not line.strip() or _indent(line) > above):
            masked.append(line[: _indent(line)] + _MASK if line.strip() else line)
            continue
        above = None
        shown = _ISSUED.sub(_MASK, mask_credentials(scrub_text(line)))
        shown, _ = _named_masked(_FLAG.sub(_flag_masked, shown))
        # Told by the line as it came: a mask may have hidden the `|` itself.
        if _named_masked(line)[1]:
            above = _indent(line)
        masked.append(shown)
    return "\n".join(masked)
