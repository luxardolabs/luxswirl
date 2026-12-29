"""Credentials masked out of what a job sends as it fails: a log, of any shape.

`mask_credentials` knows a secret by the `name=value` it sits in, and the log redactor
by the forms our own logs take. A job's log is somebody else's: it also holds YAML,
JSON, HTTP headers, command lines and whole private keys. A form not known here is
kept, as `credential_mask` says of its own list.

Each line is masked by itself, as each is an entry of the log: the masks read their text
as one value, and one line's secret must not hide the reason on the next.
"""

import re

from app.shared.credential_mask import mask_credentials, names_a_secret
from app.shared.log_redaction import scrub_text

_MASK = "***"

_KEY_NAME = r"[^-\n]{0,40}PRIVATE KEY[^-\n]{0,20}"
_KEY_BLOCK = re.compile(
    rf"-----BEGIN {_KEY_NAME}-----.*?-----END {_KEY_NAME}-----", re.DOTALL
)
_KEY_START = re.compile(rf"-----BEGIN {_KEY_NAME}-----")
_KEY_END = re.compile(rf"-----END {_KEY_NAME}-----")
# A whole line of a key, whatever a log writes before it: base64 to its end. Its last
# one can be any length, as can what a cut leaves of one: a line of base64 alone.
_KEY_LINE = re.compile(r"[A-Za-z0-9+/=]{48}\Z")
_KEY_REST = re.compile(r"\s*[A-Za-z0-9+/=]+\s*")
_KEY_CUT = re.compile(r"\s*[A-Za-z0-9+/=]{16,}\s*")
# What an armored key has beside those: a header, a checksum before its end.
_KEY_HEADER = re.compile(r"(?:Proc-Type|DEK-Info|Version|Comment|Hash): .*")
_KEY_CHECKSUM = re.compile(r"\s*(?:=[A-Za-z0-9+/]{4})?\s*")

# Tokens told by how their issuer writes them, whatever stands beside them.
_ISSUED = re.compile(
    r"\b(?:(?:gh[pousr]_|github_pat_|gl(?:pat|rt|dt)-|glsa_|xox[abeoprs]-|[sr]k_live_"
    r"|shpat_|dop_v1_|whsec_|xapp-|dckr_pat_|pypi-|npm_|hv[bs]\.|AIza|AGE-SECRET-KEY-)[\w-]{10,}+|sk-[\w-]{20,}+|ya29\.[\w-]{10,}+|SG\.[\w-]{10,}+\.[\w-]++|eyJ[\w-]{5,}+\.[\w-]++\.[\w-]*+)"
)

# `name: value`, the name quoted (JSON, a quote in a JSON string escaped) or bare (YAML,
# a header). A bare one is followed by a space, or a host and its port would be one, and
# is no part of a path.
_NAMED = re.compile(
    r"(?P<quote>\\?[\"'])(?P<quoted>[^\"'\\\n]{1,256}+)(?P=quote)\s*+:\s*+"
    r"|(?<![\w.%/\\-])(?P<bare>[\w.%\[\]-]{1,256}+)\s?:(?=[\s\"']|\Z)\s*+"
)
# `name:value`, whose value is one word: a host's port and a path's are none.
_TIGHT = re.compile(
    r"(?<![\w.%/\\-])([\w%\[\]-]{1,256}+):(?!//|\d{1,5}(?:[\s,;:)/]|\Z))[^\s\"']++"
)
# `name => value` (Ruby, PHP), `name := value` (Go), read as the above once its arrow is a `:`.
_ARROW = re.compile(r"(?<![\w.%\[\]-])([\w.%\[\]-]{1,256}+)([\"']?)\s*+(?:=>|:=)\s*+")
_QUOTED_VALUE = re.compile(
    r"\\\"(?:(?!\\\").)*+(?:\\\")?" r'|"(?:\\.|[^"\\])*+"?' r"|'(?:\\.|''|[^'\\])*+'?"
)
_JSON_FIGURE = re.compile(r"[^\s,}\]\[{]++")
_WORD = re.compile(r"\S++")
# Bare, these name a part of a system, or count something, more often than a secret.
_PARTS = frozenset({"auth", "session", "keys"})
# Headers, whose value is the whole of the line, unless that reads as a sentence.
_HEADER = re.compile(r"(?i)(?:proxy-)?authorization|(?:set-)?cookie")
_SCHEME = r"(?:basic|bearer|digest|token|negotiate|ntlm|apikey|hawk)"
_HEADER_VALUE = re.compile(rf"(?i){_SCHEME}\b|[^\s=]++=|\S++\s*\Z")
# `authorization=Basic value`, as a line of `key=value` has it.
_SCHEMED = re.compile(
    rf"(?i)\b(authorization(?:\s*+=\s*+|:(?=\S)))(?:{_SCHEME}\s++)?[^\s,;\"']++"
)
# A file whose name ends as a secret's does, before what is wrong with it.
_KEY_FILE = re.compile(r"(?i).+\.keys?")
# A line of `env`, or of `set -x`: its value is not quoted, and may hold any character.
_ENV_LINE = re.compile(
    r"(\s*+(?:\++\s*+)?(?:export |declare -x )?)([A-Za-z_]\w*+)=(\S++)\s*+"
)
# `--password value`, as a list of arguments has it too, and curl's `-u name:value`.
_FLAG = re.compile(r"(?<!\S)(--?)([A-Za-z][\w-]*+)(\s++)(?!-)(\S++)")
_LISTED_FLAG = re.compile(
    r"([\"'])--?([A-Za-z][\w-]*+)\1,\s*+(?:'[^'\n]*+'?|\"[^\"\n]*+\"?)"
)
_USER_FLAG = re.compile(r"(?<!\S)(-u|--user)((?:(?<=-u)|[\s=]\s*+)[^\s:]++:)\S++")
# Go's `name:value@tcp(host)/base`.
_GO_DSN = re.compile(
    r"(?<![^\s\"'])((?:\w++=)?+[^\s:@\"']++:)[^\s@\"']++(?=@(?:tcp|unix)\()"
)
# SQL that sets a password, which a failed restore prints.
_SQL = re.compile(
    r"(?i)\b(identified(?:\s++with\s++\S++)?\s++by|password)(\s++)"
    r"(?:'[^']*+'?|\"[^\"]*+\"?)"
)
# A value that is the lines after it: YAML's block, a list or an object left open.
_ON_THE_NEXT_LINES = re.compile(r"(?:[|>][+-]?|[\[{])?\s*\Z")


def _hide_before(lines: list[str], number: int) -> None:
    """Hide the lines of a key that ends at line `number` and has no start."""
    above = number - 1
    while above >= 0 and _KEY_CHECKSUM.fullmatch(lines[above]):
        above -= 1
    if above < 0:
        return
    # The last one is told by being base64 alone, or by the whole line before it: a
    # log can also name a key's end in a sentence.
    if _KEY_REST.fullmatch(lines[above]) or (
        above > 0 and _KEY_LINE.search(lines[above - 1])
    ):
        lines[above:number] = [_MASK] * (number - above)
        above -= 1
    while above >= 0 and _KEY_LINE.search(lines[above]):
        lines[above] = _MASK
        above -= 1
    if above == 0 and _KEY_REST.fullmatch(lines[0]):
        lines[0] = _MASK


def _hide_after(lines: list[str], number: int) -> None:
    """Hide the lines of a key that starts at line `number` and has no end."""
    for below in range(number + 1, len(lines)):
        line = lines[below]
        if not (
            not line.strip()
            or _KEY_LINE.search(line)
            or _KEY_CUT.fullmatch(line)
            or _KEY_HEADER.match(line)
        ):
            return
        lines[below] = _MASK if line.strip() else line


def _without_keys(text: str) -> str:
    """`text` with each private key hidden, one whose start or end is missing too."""
    lines = _KEY_BLOCK.sub(_MASK, text).split("\n")
    for number, line in enumerate(lines):
        if end := _KEY_END.search(line):
            _hide_before(lines, number)
            lines[number] = _MASK + line[end.end() :]
        elif start := _KEY_START.search(line):
            _hide_after(lines, number)
            lines[number] = line[: start.start()] + _MASK
    return "\n".join(lines)


def _is_secret(name: re.Match[str]) -> bool:
    if quoted := name["quoted"]:
        return names_a_secret(quoted)
    # The last of `spring.datasource.password`; `auth.example.com` is a host.
    word = name["bare"].rpartition(".")[2]
    if word.endswith(("Error", "Exception")):
        return False
    return word.lower() not in _PARTS and names_a_secret(word)


def _begins(line: str, name: re.Match[str]) -> bool:
    """Whether a name begins its entry (a line of YAML, an item of a list), so that its
    value runs to the end. In a sentence what follows is why something failed:
    `failed to get token: connection refused`."""
    before = line[: name.start()].rstrip()
    return not before.strip(" \t>+<*#-") or before[-1] in "{(,\"'"


def _value_end(line: str, name: re.Match[str]) -> int:
    """Where the value after `name` ends: a quoted one at its quote, a figure in JSON
    where it does, one in a sentence with its first word, any other with the line."""
    value = _QUOTED_VALUE.match(line, name.end())
    if value is None and name["quoted"]:
        value = _JSON_FIGURE.match(line, name.end())
    elif value is None and not (
        _begins(line, name)
        or (_HEADER.fullmatch(name["bare"]) and _HEADER_VALUE.match(line, name.end()))
    ):
        value = _WORD.match(line, name.end())
    return value.end() if value else len(line)


def _is_of_a_file(line: str, name: re.Match[str]) -> bool:
    """Whether a name is a file's, and what follows is what is wrong with it:
    `server.key: Permission denied`, `cannot stat 'secrets': Permission denied`."""
    if line[name.end() : name.end() + 1] in ("'", '"', "\\"):
        return False
    if name["quoted"]:
        return not _begins(line, name)
    return (
        _KEY_FILE.fullmatch(name["bare"]) is not None
        and len(line[name.end() :].split(None, 1)) > 1
    )


def _quoted_masked(line: str) -> str:
    """`line` with each quoted value after a quoted name of a secret masked: first,
    since a mask that knows no escaped quote would end the value at one."""
    kept: list[str] = []
    at = 0
    while name := _NAMED.search(line, at):
        kept.append(line[at : name.end()])
        at = name.end()
        value = _QUOTED_VALUE.match(line, at) if name["quoted"] else None
        if value and names_a_secret(name["quoted"]):
            kept.append(_MASK)
            at = value.end()
    return "".join(kept) + line[at:]


def _named_masked(line: str) -> str:
    """`line` with the value after each name of a secret masked."""
    kept: list[str] = []
    at = 0
    while name := _NAMED.search(line, at):
        kept.append(line[at : name.end()])
        at = name.end()
        if line[at:].strip() and _is_secret(name) and not _is_of_a_file(line, name):
            kept.append(_MASK)
            at = _value_end(line, name)
    return "".join(kept) + line[at:]


def _opens(line: str) -> bool:
    """Whether the line ends in the name of a secret whose value is the lines after it."""
    at = 0
    while name := _NAMED.search(line, at):
        at = name.end()
        if (
            _ON_THE_NEXT_LINES.match(line, at)
            and _is_secret(name)
            and (name["quoted"] or _begins(line, name))
        ):
            return True
    return False


def _arrow_read(arrow: re.Match[str]) -> str:
    name, quote = arrow.groups()
    return f"{name}{quote}: " if names_a_secret(name) else arrow[0]


def _flag_masked(flag: re.Match[str]) -> str:
    dashes, name, space, _ = flag.groups()
    return f"{dashes}{name}{space}{_MASK}" if names_a_secret(name) else flag[0]


def _listed_masked(flag: re.Match[str]) -> str:
    quote, name = flag.groups()
    if not names_a_secret(name):
        return flag[0]
    return f"{flag[0].partition(',')[0]}, {quote}{_MASK}{quote}"


def _tight_masked(pair: re.Match[str]) -> str:
    name = pair[1]
    secret = name.lower() not in _PARTS and names_a_secret(name)
    return f"{name}:{_MASK}" if secret else pair[0]


def _line_masked(line: str) -> str:
    env = _ENV_LINE.fullmatch(line)
    if env and names_a_secret(env[2]):
        return f"{env[1]}{env[2]}={_MASK}"
    line = _SCHEMED.sub(rf"\1{_MASK}", _quoted_masked(line))
    line = _GO_DSN.sub(rf"\1{_MASK}", _LISTED_FLAG.sub(_listed_masked, line))
    shown = _ISSUED.sub(_MASK, mask_credentials(scrub_text(line), log=True))
    shown = _TIGHT.sub(_tight_masked, shown)
    shown = _USER_FLAG.sub(rf"\1\2{_MASK}", _FLAG.sub(_flag_masked, shown))
    return _named_masked(_SQL.sub(rf"\1\2{_MASK}", shown))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def mask_log(text: str) -> str:
    """`text`, a log, with every credential masked that this module knows a form of."""
    masked: list[str] = []
    # How far in the line is whose secret is on the lines after it: those further in,
    # and a YAML list's, which may stand as far in as its name.
    above: int | None = None
    for line in _without_keys(text).split("\n"):
        if above is not None and (
            not line.strip()
            or _indent(line) > above
            or (_indent(line) == above and line.lstrip().startswith("- "))
        ):
            masked.append(line[: _indent(line)] + _MASK if line.strip() else line)
            continue
        line = _ARROW.sub(_arrow_read, line)
        # Told by the line as it came: a mask may hide the `|` itself.
        above = _indent(line) if _opens(line) else None
        masked.append(_line_masked(line))
    return "\n".join(masked)
