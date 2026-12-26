"""The options of a MySQL check's URL: `ssl`, once, and no other.

The check hands its driver the user, password, host, port and database, and asks for
TLS when `ssl` is true. Anything else written after the address does nothing, and what
another client calls it (`SSL=true`, `ssl-mode=REQUIRED`, `sslmode=require`) would
leave a check its owner believes encrypted sending its login in plain text. So the
server refuses it when a check is written (`_check_endpoints`), and the agent before
it opens a connection.
"""

import re
from urllib.parse import parse_qsl, unquote, urlparse

TLS_ON = frozenset({"true", "1", "yes", "required"})
TLS_OFF = frozenset({"false", "0", "no"})

# TLS asked for in the database's name, where another separator than `?` puts it
# (`/db&ssl=true`, `/db;SSL Mode=Required`, `/db%3FuseSSL`): the login would go out in
# plain text before the server refused the name. Broad on purpose: a name like
# `r&d_tls` is refused with it, and one like `ssl_certs` is not.
_TLS_IN_NAME = re.compile(r"(ssl|tls)[^=]*=|[?&;,|].*(ssl|tls)", re.IGNORECASE)

# None quotes the URL, nor names the option: in a password holding a `?` or a `#`, what
# follows it is read as one.
UNREAD_OPTION = (
    "Invalid MySQL connection string: `ssl` is the only option a MySQL check reads, "
    "in lower case. Write ?ssl=true at its end for TLS and remove any other option"
)
SSL_TWICE = "Invalid MySQL connection string: write ssl=true or ssl=false, once"
INVALID_SSL = "Invalid ssl value: write ssl=true or ssl=false"


def mysql_options_refusal(url: str) -> str | None:
    """Why a MySQL check cannot take the options of `url`, or None when it reads
    them all. A URL that cannot be parsed is another rule's to refuse."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    options = parse_qsl(parsed.query, keep_blank_values=True)
    if (
        parsed.fragment
        or any(name != "ssl" for name, _ in options)
        or _TLS_IN_NAME.search(unquote(parsed.path))
    ):
        return UNREAD_OPTION
    if len(options) > 1:
        return SSL_TWICE
    if options and options[0][1].lower() not in TLS_ON | TLS_OFF:
        return INVALID_SSL
    return None


def asks_for_tls(url: str) -> bool:
    """Whether `url`, whose options `mysql_options_refusal` takes, asks for TLS."""
    return any(
        name == "ssl" and value.lower() in TLS_ON
        for name, value in parse_qsl(urlparse(url).query)
    )
