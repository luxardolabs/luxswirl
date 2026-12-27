"""The log redactor both services pass to `configure_logging(redact=...)`.

Every log line goes through `scrub` before it is written: once for the envelope
(the message and any traceback), once for the caller's fields (`extra=` and the
bound `log_context`), each as a flat dict. It masks credentials wherever they
appear: a connection-string password, a Bearer token, `api_key=`/`auth_key=`/
`password=` pairs and JSON password fields, a credential LuxSwirl itself issues (by its
prefix, `own_credential`), the values a database error quotes
(PostgreSQL's DETAIL, asyncpg's refused argument), and the whole value of any field
whose NAME says it is secret (`password`, `api_key`, `token`, ...). Keys match
in any case, and a value is masked whole, up to its delimiter.

It is the backstop, not the control: a call site still names every field it
writes (`repo.log_fields_explicit`), and logs identifiers, never credentials.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from .own_credential import mask_own_credentials
from .secret_mask import SecretMask

_MASK = "***"

# Where a key=value secret ends: whitespace, a quote, or a list/query delimiter.
_VALUE = r"[^\s;,&\"']+"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Connection strings: mysql://user:PASSWORD@host -> mysql://user:***@host.
    # The user name may be empty (postgresql://:PASSWORD@host). The password
    # runs from the first `:` to the LAST @ before the host (a password may
    # contain `:` or `@`), so the match is greedy up to whitespace or a quote.
    (re.compile(r"://([^:/@\s]*):[^\s\"]*@"), r"://\1:***@"),
    # ... or the user name may hold an `@`: then what follows the `:` may be a port.
    (
        re.compile(r"://([^:/@\s]*+@[^:/\s]*+):(?!\d{1,5}(?:[/?#,\s\"']|\Z))[^\s\"]*@"),
        r"://\1:***@",
    ),
    # JSON / Python-literal password fields, any case
    (re.compile(r'"(password)"\s*:\s*"[^"]*"', re.IGNORECASE), r'"\1":"***"'),
    (re.compile(r"'(password)'\s*:\s*'[^']*'", re.IGNORECASE), r"'\1':'***'"),
    # Bearer tokens, any case
    (re.compile(r"(bearer)\s+[\w\-\.~+/=]+", re.IGNORECASE), r"\1 ***"),
    # key=value / key: value credentials, any case, masked up to the delimiter
    (
        re.compile(rf"(api_key|auth_key|password)(\s*[=:]\s*){_VALUE}", re.IGNORECASE),
        r"\1\2***",
    ),
    # A database error quotes what a write bound: PostgreSQL's DETAIL names a
    # duplicated or missing key's values and a failing row's every column, and
    # asyncpg an argument it could not encode. The columns stay; values go.
    (re.compile(r"(Key \([^)\n]*\)=)\(.*\)"), r"\1(***)"),
    (re.compile(r"(Failing row contains )\(.*\)"), r"\1(***)"),
    (re.compile(r"(query argument \$\d+: ).*"), r"\1***"),
    # ... and the codec or the server names the value it could not read.
    (re.compile(r"(invalid [A-Za-z ]+ )'[^'\n]*'"), r"\1'***'"),
    (re.compile(r'(invalid input syntax for type [\w ]+: )"[^"\n]*"'), r'\1"***"'),
)

# A field whose name contains one of these is masked outright, whatever its value.
_SENSITIVE_KEYS = ("password", "api_key", "auth_key", "bearer", "token", "secret")


# The stored secrets this process has been given (`hide_in_logs`). Added to, never
# taken from: a run still going may hold a value that has since been replaced.
_hidden: set[str] = set()
_hidden_mask = SecretMask(())


def hide_in_logs(values: Iterable[str]) -> None:
    """Mask `values` in every line logged from now on, in the forms a target or a
    library quotes them (`secret_mask`)."""
    global _hidden_mask
    new = set(values) - _hidden
    if new:
        _hidden.update(new)
        _hidden_mask = SecretMask(_hidden)


def _sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(word in lowered for word in _SENSITIVE_KEYS)


def scrub_text(value: str) -> str:
    """`value` with every credential pattern masked."""
    value = _hidden_mask.text(value)
    for pattern, replacement in _PATTERNS:
        value = pattern.sub(replacement, value)
    return mask_own_credentials(value)


def _scrub_value(value: object) -> object:
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, Mapping):
        return _scrub_mapping(value)
    if isinstance(value, list | tuple):
        return [_scrub_value(item) for item in value]
    return value


def _scrub_mapping(data: Mapping[Any, Any]) -> dict[Any, Any]:
    return {
        key: _MASK if isinstance(key, str) and _sensitive(key) else _scrub_value(value)
        for key, value in data.items()
    }


def scrub(line: dict[str, Any]) -> dict[str, Any]:
    """The redactor: `line` with credentials masked (see the module docstring)."""
    return _scrub_mapping(line)
