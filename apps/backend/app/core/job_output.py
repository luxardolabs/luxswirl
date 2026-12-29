"""
The end of what a job sends when it says that it failed.

A log's end says why the job failed, so that is what is kept. Whoever holds the job's
address writes it, and it goes out with alerts: it is text alone, and is shown as the
job's own words, never as a link or as markup.
"""

import re
from collections.abc import AsyncIterator
from urllib.parse import unquote_plus

from app.core.job_log_mask import mask_log
from app.shared.credential_mask import mask_url_paths

# How much of the end is kept, in bytes.
KEPT_BYTES = 4096
# How much of it is masked before the rest is cut off: a password the cut fell in would
# no longer read as one.
_MASKED_BYTES = 2 * KEPT_BYTES
# How much is read to find the end. A web server in front refuses a larger body itself.
MOST_READ_BYTES = 16 * 1024 * 1024

# What a terminal reads as an instruction (a color, a moved cursor, a title), and every
# control, direction or invisible character but a tab and a line break.
_TERMINAL = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)|[ -/]+[0-~]|.)?"
)
_LINE_BREAK = re.compile("\r\n?|[\x0b\x0c\x85\u2028\u2029]")
_CONTROL = re.compile(
    "[\x00-\x08\x0e-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff"
    "\u00ad\u180e\u2060-\u2064]"
)
# What a space, a line break, a `:` and a `=` become in a form's field.
_FORM_ENCODED = re.compile(r"(?i)%(?:20|0a|3a|3d)")
# Where a value ends, for text whose first one is cut.
_VALUE_END = re.compile(r"[\s\"',;&@]")


class LastBytes:
    """The end of a body as it arrives: never more of it in memory than one of its
    chunks beside what is kept."""

    def __init__(self) -> None:
        self._end = b""
        self._read = 0

    async def read(self, chunks: AsyncIterator[bytes]) -> None:
        """Read `chunks` to their end, or to the most that is read."""
        async for chunk in chunks:
            self._read += len(chunk)
            self._end = (self._end + chunk[-_MASKED_BYTES:])[-_MASKED_BYTES:]
            if self._read >= MOST_READ_BYTES:
                return

    @property
    def anything(self) -> bool:
        """Whether anything was sent."""
        return bool(self._end)

    def text(self) -> str | None:
        """What was read, as it is stored; None when it says nothing."""
        return _storable(self._end, cut=self._read > len(self._end))


def _is_enough(lines: str) -> bool:
    """Whether `lines` say enough without the cut line before them."""
    return len(lines.strip()) >= KEPT_BYTES // 4


def _from_a_start(text: str) -> str:
    """`text`, cut at an unknown place, from its first whole line; from its first whole
    value when little follows that line, and all of it when it is one value."""
    line, _, lines = text.partition("\n")
    if _is_enough(lines):
        return lines
    end = _VALUE_END.search(line)
    return text[end.end() :] if end and text[end.end() :].strip() else text


def _storable(end: bytes, *, cut: bool) -> str | None:
    text = end.decode("utf-8", "replace")
    if _FORM_ENCODED.search(text) and not re.search(r"\s", text.strip()):
        # Sent as a form's field: read as what was put in it.
        text = unquote_plus(text)
    text = _LINE_BREAK.sub("\n", text)
    text = _CONTROL.sub("", _TERMINAL.sub("", text))
    if cut:
        text = _from_a_start(text)
    text = mask_log(text).strip()
    kept = text.encode()[-KEPT_BYTES:].decode("utf-8", "ignore")
    if kept != text:
        # Masked already, so a long line can be cut where it falls.
        _, _, lines = kept.partition("\n")
        kept = lines.strip() if _is_enough(lines) else kept
    return kept or None


def output_to_send(output: str | None) -> str | None:
    """A job's `output` as a notification carries it, and the log of notifications
    keeps it: each web address cut to its host, which is where a token sits."""
    if not output:
        return None
    return "\n".join(mask_url_paths(line, log=True) for line in output.split("\n"))


# What a mail reader makes a link of: a scheme, a `www.` name, a mail address, and a name
# or an IP address with a path or a query after it, or a port and one. A name alone is
# left, since it reads as a file's does.
_SCHEME = re.compile(r"(?i)\b(https?|ftp|mailto|tel|sms):|:(?=//)")
_WWW = re.compile(r"(?i)(?<![a-z0-9])(www\d*)\.")
_MAIL_AT = re.compile(r"(?<=[^\s@])@(?=[^\s@])")
_NAME_AND_PATH = re.compile(r"(?<![\w./-])\.?(?:[\w-]++\.)++[\w-]++(?=(?::\d++)?[/?#])")


def without_links(output: str) -> str:
    """`output` with each address in it written so that a mail reader makes no link of
    it; a bare name (`example.com`) stays, and some readers link that."""
    output = _SCHEME.sub(lambda found: f"{found[1] or ''}[:]", output)
    output = _NAME_AND_PATH.sub(lambda found: found[0].replace(".", "[.]"), output)
    return _MAIL_AT.sub("[@]", _WWW.sub(r"\1[.]", output))
