"""
The end of what a job sends when it says that it failed.

A log's end says why the job failed, so that is what is kept. Whoever holds the job's
address writes it, and it goes out with alerts: it is text alone, and is shown as the
job's own words, never as a link or as markup.
"""

import re
from collections.abc import AsyncIterator, Callable

from app.core.credential_mask import mask_credentials, mask_url_paths
from app.shared.log_redaction import scrub_text

# How much of the end is kept, in bytes.
KEPT_BYTES = 4096
# How much of it is masked before the rest is cut off: a password the cut fell in would
# no longer read as one.
_MASKED_BYTES = 2 * KEPT_BYTES
# How much is read to find the end. A web server in front refuses a larger body itself.
MOST_READ_BYTES = 16 * 1024 * 1024

# What a terminal reads as an instruction (a color, a moved cursor, a title), and every
# control or direction character but a tab and a line break.
_TERMINAL = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)|[ -/]+[0-~]|.)?"
)
_LINE_BREAK = re.compile("\r\n?|[\x0b\x0c\x85\u2028\u2029]")
_CONTROL = re.compile(
    "[\x00-\x08\x0e-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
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

    def text(self) -> str | None:
        """What was read, as it is stored; None when it says nothing."""
        return _storable(self._end, cut=self._read > len(self._end))


def _by_line(mask: Callable[[str], str], text: str) -> str:
    """`text` with each line masked by itself, as each is an entry of a log: the masks
    read their text as one value, and would take a whole log for a connection string."""
    return "\n".join(mask(line) if line else line for line in text.split("\n"))


def _from_a_start(text: str) -> str:
    """`text`, cut at an unknown place, from its first whole line; from its first whole
    value when it is one line, and all of it when it is one value."""
    _, _, lines = text.partition("\n")
    if lines.strip():
        return lines
    end = _VALUE_END.search(text)
    return text[end.end() :] if end and text[end.end() :].strip() else text


def _storable(end: bytes, *, cut: bool) -> str | None:
    text = _LINE_BREAK.sub("\n", end.decode("utf-8", "replace"))
    text = _CONTROL.sub("", _TERMINAL.sub("", text))
    if cut:
        text = _from_a_start(text)
    text = _by_line(lambda line: mask_credentials(scrub_text(line)), text).strip()
    kept = text.encode()[-KEPT_BYTES:].decode("utf-8", "ignore")
    if kept != text:
        # Masked already: a line longer than what is kept is cut where it falls.
        _, _, lines = kept.partition("\n")
        kept = lines.strip() or kept
    return kept or None


def output_to_send(output: str | None) -> str | None:
    """A job's `output` as a notification carries it, and the log of notifications
    keeps it: each web address cut to its host, which is where a token sits."""
    return _by_line(mask_url_paths, output) if output else None


def without_links(output: str) -> str:
    """`output` with each web address written so that a mail reader makes no link of
    it."""
    return re.sub(r"(?i)\b(www)\.", r"\1[.]", output.replace("://", "[:]//"))
