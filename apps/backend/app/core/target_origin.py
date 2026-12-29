"""A check's target cut to where it points: its scheme, host and port, nothing else.

`mask_credentials` works from a list of the forms a credential takes, and a list of
that kind never ends: an unlisted query key, a token in an ordinary path segment, a
double-encoded value are shown as written. So a reader who does not hold the
credential (a viewer, the unauthenticated `/metrics`) is not shown the target through
the list at all. It is parsed, and only the parts that cannot carry a secret are kept:
`https://user:pw@api.example.com:8443/v1?token=x` is shown as
`https://api.example.com:8443`.

The parse fails closed. When the text cannot be read as a host and a port with
certainty, the host is shown as `***`: an `@` anywhere after where the authority
seems to end (a userinfo holding `/`, `?`, `#`, `;` or a space splits it early, and
the real host follows that `@`), an IPv6 zone, a port that is no number.

Forms read:
- A URL, `scheme://[userinfo@]host[:port][/path][?query]`, JDBC's
  `jdbc:postgresql://` and SQL Server's `;key=value` tail included.
- A `key=value` connection string (libpq, ODBC, ADO): only its `host` / `server` /
  `data source` and `port` are kept, as `host=... port=...`.
  Drivers quote a value differently, so a string is read each way it can be, and
  hidden when two readings name another host or port, or one names it twice.
- A bare host, `host:port` or `[ipv6]:port`, with userinfo before an `@` dropped.

Linear in the length of the text: each step is a scan or a split, never a pattern
that can backtrack.
"""

import ipaddress
import json
import re
from collections.abc import Sequence
from typing import overload

from app.core.check_failure import shown_error_type, stored_kind
from app.core.synthetic_result import (
    is_synthetic_error,
    shown_failure,
    shown_synthetic_error,
    shown_synthetic_metrics,
)
from app.models.enum_model import CheckFailureKind, UserRole
from app.shared.credential_mask import (
    mask_credentials,
    mask_mapping,
    mask_url_paths,
)

_HIDDEN = "***"
_SYNTHETIC = "synthetic"
# The agent's size note, which stands for metrics that outgrew the server's limit.
_SIZE_NOTED = "metrics_truncated"

# The schemes a target is shown with. Any other is no scheme a check uses and can be
# text a secret was typed into (`jdbc:SECRET://`, `admin:SECRET://x@db`), so the
# whole target is hidden. A SQLAlchemy driver (`postgresql+asyncpg`) is shown only
# when it is a known one, and JDBC's prefix only before a known scheme.
_SCHEMES = frozenset(
    {
        "http", "https", "ws", "wss", "tcp", "udp", "ping", "icmp", "dns",
        "postgres", "postgresql", "mysql", "mariadb", "mssql", "sqlserver",
        "oracle", "mongodb", "redis", "rediss", "amqp", "amqps", "mqtt", "mqtts",
        "ftp", "ftps", "sftp", "ssh", "smtp", "smtps", "imap", "imaps", "ldap",
        "ldaps", "grpc", "grpcs",
    }
)  # fmt: skip
_DRIVERS = frozenset(
    {
        "asyncpg", "psycopg", "psycopg2", "pg8000", "pymysql", "aiomysql",
        "mysqldb", "mysqlconnector", "pyodbc", "aioodbc", "srv",
    }
)  # fmt: skip
_HOST_NAME = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,252})")
_PORT = re.compile(r"[0-9]{1,5}")

# Where an authority ends: a path, query, fragment, SQL Server's `;` pairs, a space.
_AUTHORITY_END = frozenset("/?#;\\ \t\r\n\f\v")
# The whitespace libpq and the ODBC drivers read: C's isspace, ASCII only. Python's
# `str.isspace` takes more (NBSP, U+3000, U+0085), which a driver reads as text.
_SPACE = frozenset(" \t\n\r\f\v")
_SEMICOLON = frozenset(";")
# A key=value string's first key: a word, so `host/x?a=b` is not read as pairs. Each
# run is possessive, so no input makes it backtrack.
_FIRST_KEY = re.compile(r"[; \t\n\r\f\v]*+([A-Za-z][A-Za-z0-9_ \t]*+)=")

# Every keyword libpq reads. A string that starts with one is libpq's, whatever `;`
# its values hold; any other with a `;` is ODBC's or ADO's.
_LIBPQ_KEYWORDS = frozenset(
    {
        "host", "hostaddr", "port", "dbname", "user", "password", "passfile",
        "require_auth", "channel_binding", "connect_timeout", "client_encoding",
        "options", "application_name", "fallback_application_name", "keepalives",
        "keepalives_idle", "keepalives_interval", "keepalives_count",
        "tcp_user_timeout", "replication", "gssencmode", "sslmode", "requiressl",
        "sslnegotiation", "sslcompression", "sslcert", "sslkey", "sslpassword",
        "sslcertmode", "sslrootcert", "sslcrl", "sslcrldir", "sslsni",
        "requirepeer", "ssl_min_protocol_version", "ssl_max_protocol_version",
        "krbsrvname", "gsslib", "gssdelegation", "service",
        "target_session_attrs", "load_balance_hosts",
    }
)  # fmt: skip

# The keys that say where a connection string connects, by dialect. An ODBC or ADO
# string (`;`-separated, a value runs to the next `;`) names its host `Server`; a
# libpq one (space-separated, a value runs to the next unescaped space) `host`. A key
# of the other dialect is not read, so a password that holds the text of one is not
# read as a host.
_ODBC_HOST_KEYS = frozenset(
    {"server", "data source", "datasource", "address", "addr", "network address"}
)
_LIBPQ_HOST_KEYS = frozenset({"host", "hostaddr"})
_PORT_KEYS = frozenset({"port"})
# What an ODBC or ADO value can be quoted with: ODBC reads braces alone, ADO quotation
# marks alone, and to each the other's are text.
_ODBC_QUOTES = ("{",)
_ADO_QUOTES = ('"', "'")


def _first_index(text: str, stops: frozenset[str], start: int = 0) -> int:
    """The index of the first character of `text` at or after `start` in `stops`."""
    for index in range(start, len(text)):
        if text[index] in stops:
            return index
    return len(text)


def _host(text: str) -> str | None:
    """`text` as a host name or IP address, lower-cased, or None. An IPv6 zone
    (`%eth0`) takes any text, so an address with one is not read."""
    if "%" in text:
        return None
    if text.startswith("[") and text.endswith("]"):
        try:
            return f"[{ipaddress.IPv6Address(text[1:-1]).compressed}]"
        except ValueError:
            return None
    if ":" in text:
        try:
            return f"[{ipaddress.IPv6Address(text).compressed}]"
        except ValueError:
            return None
    if _HOST_NAME.fullmatch(text):
        return text.lower()
    return None


def _port(text: str) -> str | None:
    """`text` as a TCP port, 1 to 65535, or None."""
    if _PORT.fullmatch(text) and 0 < int(text) < 65536:
        return str(int(text))
    return None


def _host_and_port(text: str) -> str | None:
    """`host`, `host:port` or `[v6]:port` read from `text`, or None when any part of it
    is not one."""
    if text.startswith("["):
        close = text.find("]")
        if close < 0:
            return None
        host, rest = _host(text[: close + 1]), text[close + 1 :]
        if host is None:
            return None
        if not rest:
            return host
        port = _port(rest[1:]) if rest.startswith(":") else None
        return f"{host}:{port}" if port else None
    if text.count(":") == 1:
        name, _, number = text.partition(":")
        host, port = _host(name), _port(number)
        return f"{host}:{port}" if host and port else None
    return _host(text)


def _authority(rest: str) -> str | None:
    """The host and port of `rest`, the text after a scheme's `://` (or a bare
    target), its userinfo dropped; None when they cannot be read with certainty."""
    end = _first_index(rest, _AUTHORITY_END)
    authority, after = rest[:end], rest[end:]
    # A userinfo holding one of the authority's end characters splits it early, and
    # the real host follows an `@` somewhere after the split. Nothing tells that `@`
    # from one in a query value (`?email=ops@example.com`), so any `@` after the
    # split means the host is not known.
    if "@" in after:
        return None
    if "@" in authority:
        authority = authority.rpartition("@")[2]
    if not authority:
        return None
    return _host_and_port(authority)


def _quoted_end(text: str, start: int, close: str, odbc: bool) -> int | None:
    """The index after the value quoted from `start` (its opening quote) to `close`,
    or None when the quote is never closed. In libpq a backslash escapes the next
    character; in ODBC and ADO a backslash is text and a doubled `close` (`}}`,
    `''`, `""`) escapes it."""
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\" and not odbc:
            index += 2
            continue
        if char == close:
            if odbc and text[index + 1 : index + 2] == close:
                index += 2
                continue
            return index + 1
        index += 1
    return None


def _key_values(
    text: str, odbc: bool, quotes: tuple[str, ...] = ("'",)
) -> list[tuple[str, str]] | None:
    """The (key, value) pairs of a libpq, ODBC or ADO connection string, read as its
    driver reads them, or None when it is not well formed.

    A value quoted with one of `quotes` (libpq `'...'`; ODBC `{...}`; ADO `"..."`,
    `'...'`) is read whole and must be followed by a separator (ODBC and ADO: a `;`,
    after any spaces); an unquoted one runs to the next `;` (ODBC and ADO, `odbc`) or
    to the next ASCII space no backslash escapes (libpq). So a `host=` inside a
    password is never read as a key.
    """
    separators = _SEMICOLON | _SPACE if odbc else _SPACE
    pairs: list[tuple[str, str]] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index] in separators:
            index += 1
        if index >= len(text):
            break
        equals = text.find("=", index)
        if equals < 0:
            return None
        key = _key_name(text[index:equals])
        start = equals + 1
        while start < len(text) and text[start] in _SPACE:
            start += 1
        opening = text[start : start + 1]
        if opening in quotes:
            closed = _quoted_end(text, start, "}" if opening == "{" else opening, odbc)
            if closed is None:
                return None
            end = closed
            value = text[start + 1 : end - 1]
            # A driver reads nothing between a closing quote and the separator: text
            # there is a string it would refuse, and may be a value's own tail.
            while odbc and end < len(text) and text[end] in _SPACE:
                end += 1
            if end < len(text) and text[end] not in (_SEMICOLON if odbc else _SPACE):
                return None
        else:
            end = start
            while end < len(text):
                char = text[end]
                if (char == ";") if odbc else (char in _SPACE):
                    break
                end += 2 if (char == "\\" and not odbc) else 1
            end = min(end, len(text))
            value = text[start:end]
        pairs.append((key, value))
        index = end
    return pairs


def _key_name(text: str) -> str:
    """A key as a driver compares it: lower-cased, its ASCII whitespace collapsed.
    Other whitespace is part of the key, so `Data　Source` is no host key."""
    spaced = "".join(" " if char in _SPACE else char for char in text)
    return " ".join(part for part in spaced.split(" ") if part).lower()


def _pairs(value: str, first_key: str) -> str:
    """A key=value connection string cut to its host and port keys.

    Its dialect is libpq's when it holds no `;`, ODBC's or ADO's when it holds one
    and starts with a key libpq does not read. One that starts with a libpq keyword
    and holds a `;` is either: a libpq password with a `;` in it, or an ADO string
    (Npgsql, MySqlConnector: `Host=db;Password=a b`) whose password holds a space.
    Each dialect reads the other's value tail as pairs, so it is hidden.
    """
    if ";" not in value:
        pairs = _key_values(value, odbc=False)
        # libpq refuses a string with a key it does not know: `Pwd=ab host=SECRET` is
        # another driver's, a password holding a space.
        if pairs is None or any(name not in _LIBPQ_KEYWORDS for name, _ in pairs):
            return _HIDDEN
        return _where(pairs, odbc=False) or _HIDDEN
    if _key_name(first_key) in _LIBPQ_KEYWORDS:
        return _HIDDEN
    # Read the libpq way too: an ODBC string whose value holds a space and
    # `host=` (`foo=1 host=db password=x;server=SECRET`) is read by each dialect
    # differently, and is hidden.
    as_libpq = _key_values(value, odbc=False) or []
    if any(name in _LIBPQ_HOST_KEYS | _PORT_KEYS for name, _ in as_libpq):
        return _HIDDEN
    # A password in one driver's quotes is a run of keys to another. A reading that is
    # not well formed is a string that driver refuses, and says nothing.
    readings = [
        _where(pairs, odbc=True)
        for quotes in (_ODBC_QUOTES + _ADO_QUOTES, _ODBC_QUOTES, _ADO_QUOTES)
        if (pairs := _key_values(value, odbc=True, quotes=quotes)) is not None
    ]
    if len(set(readings)) != 1:
        return _HIDDEN
    return readings[0] or _HIDDEN


def _where(pairs: list[tuple[str, str]], odbc: bool) -> str | None:
    """The host and port `pairs` name, each part that cannot be read as one hidden;
    None when they name none, or one of them twice: the second may be the tail of a
    password no quote closes (`Server=db;Pwd=ab;Server=SECRET`)."""
    host_keys = _ODBC_HOST_KEYS if odbc else _LIBPQ_HOST_KEYS
    named = [name for name, _ in pairs if name in host_keys | _PORT_KEYS]
    # Two names of one ODBC key are the key twice; libpq's two hosts are two keys.
    once = [_HIDDEN if odbc and name in host_keys else name for name in named]
    if odbc:
        once += [_HIDDEN for name, _ in pairs if name in _LIBPQ_HOST_KEYS]
    if len(set(once)) != len(once):
        return None
    hosts: list[str] = []
    ports: list[str] = []
    for name, text in pairs:
        if name in host_keys:
            hosts += _hosts_in(text, odbc=odbc, literal=name == "hostaddr")
        elif name in _PORT_KEYS:
            ports += [
                f"port={_port(part) or _HIDDEN}" for part in text.split(",") if part
            ]
    if not hosts:
        return None
    return " ".join([f"host={','.join(hosts)}", *ports])


def _hosts_in(text: str, *, odbc: bool, literal: bool) -> list[str]:
    """The hosts one host key's value names, each hidden when it cannot be read: libpq's
    comma-separated list (`literal`: IP addresses alone, as `hostaddr` takes), or
    ODBC's `tcp:host,port`."""
    parts = text.split(",")
    if odbc:
        head = parts[0]
        if head.lower().startswith(("tcp:", "np:", "lpc:")):
            head = head.partition(":")[2]
        return [
            _host_and_port(head) or _HIDDEN,
            *(_port(part.strip()) or _HIDDEN for part in parts[1:]),
        ]
    return [
        (_ip(part) if literal else _host_and_port(part)) or _HIDDEN for part in parts
    ]


def _ip(text: str) -> str | None:
    """`text` as a host when it is an IP address, else None."""
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return None
    return _host(text)


@overload
def target_origin(value: str) -> str: ...
@overload
def target_origin(value: None) -> None: ...
def target_origin(value: str | None) -> str | None:
    """`value`, a check's target or connection string, cut to its scheme, host and
    port: what a reader who does not hold its credentials is shown."""
    if not value:
        return value
    text = value.strip()
    scheme_end = text.find("://")
    if scheme_end >= 0:
        scheme = _known_scheme(text[:scheme_end])
        if scheme is None:
            return _HIDDEN
        host = _authority(text[scheme_end + 3 :])
        return f"{scheme}://{host or _HIDDEN}"
    first_key = _FIRST_KEY.match(text)
    if first_key:
        return _pairs(text, first_key.group(1))
    if text[_first_index(text, _AUTHORITY_END) :][:1] in _SEMICOLON | _SPACE:
        # Words, or a string of settings that opens with none: no target.
        return _HIDDEN
    return _authority(text) or _HIDDEN


def _known_scheme(text: str) -> str | None:
    """`text`, lower-cased, when it is a scheme a check uses (with a known driver,
    and JDBC's prefix), else None."""
    scheme = text.lower()
    base = scheme.removeprefix("jdbc:")
    name, plus, driver = base.partition("+")
    if name not in _SCHEMES or (plus and driver not in _DRIVERS):
        return None
    return scheme


_HAS_PATH = re.compile(r"://[^/?#]*+[/?#]")

_HOLDERS = frozenset({UserRole.ADMIN, UserRole.EDITOR})


def reads_full_target(role: UserRole | None) -> bool:
    """Whether `role` is shown a target past its scheme, host and port, and so may
    find a check by the rest of it. No one signed in (None) is not."""
    return role in _HOLDERS


@overload
def shown_target(value: str, role: UserRole | None) -> str: ...
@overload
def shown_target(value: None, role: UserRole | None) -> None: ...
def shown_target(value: str | None, role: UserRole | None) -> str | None:
    """A check's target or connection string as `role` is shown it: an editor or
    admin, who can open the check's form and read it whole, through
    `mask_credentials`; anyone else (a viewer, no one signed in) its scheme, host and
    port alone."""
    if reads_full_target(role):
        return mask_credentials(value)
    return target_origin(value)


def masked_metrics(metrics: dict[str, object]) -> dict[str, object]:
    """A check result's metrics as a reader who does not hold the check's credentials
    reads them: every string masked (`mask_mapping`), the DNS section's
    `nameserver` cut to its origin, as the check's own is, and the synthetic section
    as figures alone (`shown_synthetic_metrics`). The agent copies the check's
    nameserver there, and a DNS-over-HTTPS one is a URL whose path can be the
    resolver account's token, which no credential pattern names; a synthetic
    section's text is about pages the script opened, whose URLs no pattern finds."""
    masked = mask_mapping(
        {
            key: shown_synthetic_metrics(value) if key == _SYNTHETIC else value
            for key, value in metrics.items()
        }
    )
    dns = metrics.get("dns")
    shown = masked.get("dns")
    if isinstance(dns, dict) and isinstance(shown, dict):
        nameserver = dns.get("nameserver")
        if isinstance(nameserver, str):
            shown["nameserver"] = target_origin(nameserver)
    return masked


def _decoded(metrics: object) -> object:
    """A result's metrics as a mapping when they are the JSON text a row stores."""
    if isinstance(metrics, str):
        try:
            return json.loads(metrics)
        except ValueError:
            return None
    return metrics


def metrics_nameserver(metrics: object) -> str | None:
    """The nameserver a DNS result's metrics (a dict, or the JSON text a row
    stores) name, or None. The agent copies the check's there when it runs."""
    metrics = _decoded(metrics)
    dns = metrics.get("dns") if isinstance(metrics, dict) else None
    nameserver = dns.get("nameserver") if isinstance(dns, dict) else None
    return nameserver if isinstance(nameserver, str) else None


def is_synthetic_result(
    metrics: object, error: str | None, *, ran_synthetic: bool
) -> bool:
    """Whether a result is read as a synthetic run's: its check is or has ever been
    a synthetic check (`ran_synthetic`), its metrics (a mapping, or the JSON text a
    row stores) carry a synthetic section, or its `error` starts as the agent
    writes a synthetic run's failure (`is_synthetic_error`).

    Decided per result and failing closed: a check retyped away from synthetic
    keeps its old runs (and an agent not yet reloaded keeps running the old
    script), and the agent cuts an oversized result's metrics to a size note, so a
    synthetic run's own metrics cannot be relied on to say what it was; its error
    still starts with the agent's own words."""
    if ran_synthetic or is_synthetic_error(error):
        return True
    decoded = _decoded(metrics)
    return isinstance(decoded, dict) and _SYNTHETIC in decoded


@overload
def masked_error(
    error: str,
    metrics: object,
    *,
    ran_synthetic: bool,
    configured: tuple[str | None, ...],
    error_kind: str | None = None,
) -> str: ...
@overload
def masked_error(
    error: None,
    metrics: object,
    *,
    ran_synthetic: bool,
    configured: tuple[str | None, ...],
    error_kind: str | None = None,
) -> None: ...
def masked_error(
    error: str | None,
    metrics: object,
    *,
    ran_synthetic: bool,
    configured: tuple[str | None, ...],
    error_kind: str | None = None,
) -> str | None:
    """A check result's error as a reader who does not hold the check's credentials
    reads it. `metrics` are the result's (a mapping, or the JSON text a row stores)
    and `error_kind` the kind the agent named it.

    A synthetic run's (`is_synthetic_result`) is read as the type of what failed
    alone (`shown_synthetic_error`): it is text about pages the hidden script
    opened. One the agent had no process for reads so, whatever the check. Any other with a kind in the vocabulary is read as the kind's label
    (`shown_error_type`), the server's own text. A run with no kind whose metrics
    are the agent's size note is read as `shown_failure`: nothing left in it says
    a script did not write its error. Any other's has
    each of `configured` (the check's own target and DNS nameserver) and the
    nameserver its metrics name cut to its origin wherever the error quotes it
    exactly, then every other URL in it cut to its host and every credential
    masked (`mask_url_paths`): a result outlives the target it was asked for. A
    target or a DNS-over-HTTPS nameserver is a URL whose path can be a token no
    credential pattern names, and a refusal can quote it whole."""
    decoded = _decoded(metrics)
    if error and stored_kind(error_kind) is CheckFailureKind.AGENT_NO_PROCESS:
        # Of the agent, never of what its check looks at: the same for a script's run.
        return shown_error_type(error_kind)
    if is_synthetic_result(decoded, error, ran_synthetic=ran_synthetic):
        section = decoded.get(_SYNTHETIC) if isinstance(decoded, dict) else None
        return shown_synthetic_error(error, section)
    if error and (label := shown_error_type(error_kind)):
        return label
    if isinstance(decoded, dict) and decoded.get(_SIZE_NOTED) is True:
        return shown_failure(error)
    if not error:
        return error
    quoted = {value for value in (*configured, metrics_nameserver(decoded)) if value}
    for value in sorted(quoted, key=len, reverse=True):
        error = without_target(error, value)
    return mask_url_paths(error)


def without_target(text: str, target: str) -> str:
    """`text` with `target` cut to its origin wherever it is quoted. One with a path
    says so (`https://ha.lan/...`), and what a longer URL goes on with stays part of
    a path, which `mask_url_paths` cuts."""
    origin = target_origin(target) or _HIDDEN
    if _HAS_PATH.search(target):
        origin += "/..."
    return text.replace(target, origin)


def _json_string(literal: str | None) -> str | None:
    """The text of the JSON string `literal`, or None when it is none."""
    if literal is None:
        return None
    try:
        value = json.loads(literal)
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def bucket_error(
    errors: Sequence[str] | None,
    metrics: object,
    *,
    size_noted: bool,
    nameservers: Sequence[str | None] | None,
    error_kinds: Sequence[str | None] | None,
    masked: bool,
    ran_synthetic: bool,
    configured: tuple[str | None, ...],
) -> str | None:
    """A history bucket's distinct `errors`, joined with `; `, each read as
    `masked_error` reads its own result's when `masked`. `metrics` are the
    bucket's newest result's; when any of its results was cut to the size note
    (`size_noted`), every error is judged as one that was, since which one it
    was is no longer known. Each of `nameservers` (the `"nameserver"` values the
    metrics of the bucket's failed results hold, as the JSON strings they are
    stored as) is cut in every error, as a result's own is in its error.
    `error_kinds` are the distinct kinds of its failed results (None for one
    with no kind): when every one is a kind in the vocabulary and no error is a
    synthetic run's, the bucket reads as their labels, since which error is
    whose is no longer known. One whose every failure is the agent's having no
    process reads so, a synthetic check's too."""
    if not masked:
        shown: list[str | None] = list(errors or ())
    else:
        judged = {_SIZE_NOTED: True} if size_noted else metrics
        labels = [shown_error_type(kind) for kind in error_kinds or ()]
        # The agent's own trouble, whatever the check: read so of a script's run too.
        if errors and set(map(stored_kind, error_kinds or ())) == {
            CheckFailureKind.AGENT_NO_PROCESS
        }:
            return labels[0]
        if (
            errors
            and labels
            and all(labels)
            and not any(
                is_synthetic_result(judged, error, ran_synthetic=ran_synthetic)
                for error in errors
            )
        ):
            shown = list(labels)
        else:
            named = tuple(_json_string(each) for each in nameservers or ())
            shown = [
                masked_error(
                    error,
                    judged,
                    ran_synthetic=ran_synthetic,
                    configured=(*configured, *named),
                    error_kind=None,
                )
                for error in errors or ()
            ]
    return "; ".join(dict.fromkeys(error for error in shown if error)) or None
