"""A secret's value cut out of text, in the forms something it was sent to echoes.

A target can quote what it was sent, as it came or written another way: in a URL, in
JSON or HTML, in base64. Each value is known here in those forms, and each is replaced
by `***`. Another encoding, or a piece of a value, is not known: a mask limits what an
honest target gives away, and stops nobody who may choose what the target answers.
"""

from __future__ import annotations

import base64
import binascii
import html
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote, quote_plus

MASK = "***"
# Shorter than this, a form is found in ordinary text.
SHORTEST = 8
# An `Authorization` value with its scheme.
_SCHEME = re.compile(r"(?:Bearer|Basic|Token|ApiKey|Digest)\s+(\S+)", re.IGNORECASE)


def _in_base64(raw: bytes) -> set[str]:
    """What `raw` reads as inside a longer base64 text, wherever in it `raw` starts."""
    found: set[str] = set()
    for before in range(3):
        encoded = base64.b64encode(b"\0" * before + raw).decode()
        whole = encoded[(before * 8 + 5) // 6 : (before + len(raw)) * 8 // 6]
        found |= {whole, whole.replace("+", "-").replace("/", "_")}
    return found


def _decoded(value: str) -> set[str]:
    """What a base64 `value` says, when that is text, and the password of a
    `user:password` in it."""
    padded = value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4)
    try:
        said = base64.b64decode(
            padded.replace("-", "+").replace("_", "/"), validate=True
        )
        text = said.decode()
    except binascii.Error, ValueError:
        return set()
    if not text.isprintable():
        return set()
    return {text, text.partition(":")[2]}


def _by_number(text: str, signs: str) -> set[str]:
    """JSON's text with each of `signs` written as its number, as Go, .NET and PHP do
    so that a page can hold it."""
    lower = re.sub(f"[{re.escape(signs)}]", lambda hit: f"\\u{ord(hit[0]):04x}", text)
    upper = re.sub(f"[{re.escape(signs)}]", lambda hit: f"\\u{ord(hit[0]):04X}", text)
    return {lower, upper}


def _in_html(text: str) -> set[str]:
    """`text` as Python, Go, PHP and .NET write it into a page: they differ on the
    quotation marks, and Go's templates write a plus sign by its number."""
    base = html.escape(text, quote=False)
    return {
        base.replace('"', double).replace("'", single).replace("+", plus)
        for double in ("&quot;", "&#34;")
        for single in ("&#x27;", "&#39;", "&#039;", "'")
        for plus in ("+", "&#43;")
    }


def _written(text: str) -> set[str]:
    """`text` as a URL, JSON, HTML and Python write it."""
    quoted = {quote(text, safe=kept) for kept in ("", "/", "!*'()", "!*'();/?:@&=+$,#")}
    # The second as Java and a browser's form write it.
    quoted |= {quote_plus(text), quote_plus(text, safe="*").replace("~", "%7E")}
    as_json = {json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}
    as_json |= {
        form
        for each in as_json
        for s in ("&<>", "&<>'+`")
        for form in _by_number(each, s)
    }
    # .NET writes a quotation mark by its number too.
    as_json |= {each.replace('\\"', "\\u0022") for each in as_json}
    # What Python writes of a longer text that holds both kinds of quotation mark.
    both = "'\""
    return {
        text,
        html.escape(text, quote=False),
        repr(text + both)[1:-4],
        repr((text + both).encode())[2:-4],
        *quoted,
        *(re.sub(r"%[0-9A-F]{2}", lambda hit: hit[0].lower(), each) for each in quoted),
        *as_json,
        *(each.replace("/", "\\/") for each in as_json),
        *_in_html(text),
        repr(text)[1:-1],
        repr(text.encode())[2:-1],
    }


def _quoted_again(form: str) -> set[str]:
    """`form` as Python or JSON quotes a text that holds it already: an exception with
    two arguments, a list, a page's bytes made text."""
    # What Python writes of a longer text that holds both kinds of quotation mark.
    both = form + "'\""
    return {
        repr(form)[1:-1],
        repr(both)[1:-4],
        repr(form.encode())[2:-1],
        repr(both.encode())[2:-4],
        json.dumps(form)[1:-1],
        json.dumps(form, ensure_ascii=False)[1:-1],
    }


def forms_of(value: str) -> frozenset[str]:
    """Every form of `value` a mask looks for."""
    # `Bearer abc`, `Basic abc`: the credential without its scheme. Never the words of a
    # passphrase, which an honest page says too.
    scheme = _SCHEME.fullmatch(value)
    parts = {value, scheme[1]} if scheme else {value}
    said = {text for part in parts for text in _decoded(part)}
    forms = {form for part in parts | said for form in _written(part)}
    forms |= {again for form in forms for again in _quoted_again(form)}
    forms |= {form for part in parts | said for form in _in_base64(part.encode())}
    return frozenset(form for form in forms if len(form) >= SHORTEST)


def _encoded(text: str, charset: str) -> bytes:
    """`text` as it stands inside a longer one, without the mark a charset starts with."""
    start = "".encode(charset)
    return text.encode(charset).removeprefix(start)


class SecretMask:
    """Replaces each form of some values."""

    def __init__(self, values: Iterable[str]) -> None:
        found = {form for value in values for form in forms_of(value)}
        # The longest first: a form inside another would leave the rest of it.
        self._forms = sorted(found, key=lambda form: (-len(form), form))

    def __bool__(self) -> bool:
        return bool(self._forms)

    def text(self, text: str) -> str:
        """`text` without the values."""
        for form in self._forms:
            if form in text:
                text = text.replace(form, MASK)
        return text

    def value(self, value: Any) -> Any:
        """`value`, which JSON carries as it is, without the values: in every string and
        key of it, and in a figure that holds one."""
        if not self._forms:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {self.value(key): self.value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.value(item) for item in value]
        if isinstance(value, int | float):
            # A figure that holds one, longer or below zero too, is hidden whole.
            said = str(value)
            return value if self.text(said) == said else MASK
        return value

    def byte_forms(self, charset: str) -> list[tuple[bytes, bytes]]:
        """The forms as an answer's bytes hold them, each with the mask in the same
        charset, so that what follows still reads: in the answer's own `charset`, and in
        those a page is written in without saying so."""
        found: dict[bytes, bytes] = {}
        for each in ("utf-8", "utf-16-le", "utf-16-be", charset):
            for form in self._forms:
                # swallowed-exceptions: a page cannot hold in its charset what that charset has no letters for
                try:
                    found.setdefault(_encoded(form, each), _encoded(MASK, each))
                except UnicodeError:
                    continue
        return sorted(found.items(), key=lambda pair: -len(pair[0]))
