"""How an agent that watches its server tells its owner, read from its environment.

It watches once it is given a way to tell: a mail server, a webhook, or both. The
credentials are taken out of the environment as they are read, so no process the agent
starts is given them; they are in no config, result, report or `repr`, and are hidden in
every log line.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

import httpx

from app.shared.log_redaction import hide_in_logs
from app.shared.url_security import is_internal_destination

URL_VARIABLE = "LUXSWIRL_EMERGENCY_WEBHOOK_URL"
SECRET_VARIABLE = "LUXSWIRL_EMERGENCY_WEBHOOK_SECRET"
CHECKS_VARIABLE = "LUXSWIRL_EMERGENCY_CHECKS"
TEST_VARIABLE = "LUXSWIRL_EMERGENCY_TEST_DAYS"
HOST_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_HOST"
PORT_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_PORT"
SECURITY_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_SECURITY"
USER_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_USER"
PASSWORD_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_PASSWORD"
FROM_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_FROM"
TO_VARIABLE = "LUXSWIRL_EMERGENCY_SMTP_TO"

VARIABLES = (
    URL_VARIABLE,
    SECRET_VARIABLE,
    CHECKS_VARIABLE,
    TEST_VARIABLE,
    HOST_VARIABLE,
    PORT_VARIABLE,
    SECURITY_VARIABLE,
    USER_VARIABLE,
    PASSWORD_VARIABLE,
    FROM_VARIABLE,
    TO_VARIABLE,
)

# How often a test message shows that the way still works, unless a setting says.
TEST_EVERY_DAYS = 7
_MOST_TEST_DAYS = 365
_MOST_RECIPIENTS = 20
# A path or query as short as this is a word log lines hold for other reasons.
_SHORTEST_HIDDEN_PATH = 16

type Security = Literal["starttls", "ssl", "none"]
_PORTS: dict[Security, int] = {"starttls": 587, "ssl": 465, "none": 25}


@dataclass(frozen=True)
class WebhookSettings:
    """Where to post."""

    url: str = field(repr=False)
    secret: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class MailSettings:
    """Which mail server to send through, and from whom to whom."""

    host: str
    port: int
    security: Security
    sender: str
    to: tuple[str, ...]
    user: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class EmergencySettings:
    """How to tell, of which checks, and how often to try the way out."""

    webhook: WebhookSettings | None = None
    mail: MailSettings | None = None
    # The only checks a message names; None for every check of the agent.
    checks: frozenset[str] | None = None
    # 0 for one test message alone, when the settings are new.
    test_every_days: int = TEST_EVERY_DAYS

    def fingerprint(self, salt: bytes) -> str:
        """What tells these ways of telling from others, kept on the agent's disk to
        know new ones by. Slow and salted, since a password is in it."""
        said = json.dumps(
            [
                [self.webhook.url, self.webhook.secret] if self.webhook else None,
                [
                    self.mail.host,
                    self.mail.port,
                    self.mail.security,
                    self.mail.sender,
                    self.mail.to,
                    self.mail.user,
                    self.mail.password,
                ]
                if self.mail
                else None,
            ]
        )
        return hashlib.scrypt(said.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def take_settings() -> EmergencySettings | None:
    """The settings the environment holds, taken out of it; None when it names no way
    to tell anybody.

    Raises:
        ValueError: They cannot be used; it names the variable, never its value.
    """
    given = {name: os.environ.pop(name, "").strip() for name in VARIABLES}
    hide_in_logs(
        [
            value
            for name in (
                URL_VARIABLE,
                SECRET_VARIABLE,
                USER_VARIABLE,
                PASSWORD_VARIABLE,
            )
            if (value := given[name])
            # An address of a scheme alone: no credential, and in every other one.
            and not (name == URL_VARIABLE and value.endswith("://"))
        ]
    )
    if not any(given.values()):
        return None
    webhook, mail = _webhook(given), _mail(given)
    if webhook is None and mail is None:
        raise ValueError(
            f"{URL_VARIABLE} and {HOST_VARIABLE} are empty: there is no way to tell "
            "anybody"
        )
    return EmergencySettings(
        webhook=webhook,
        mail=mail,
        checks=_names(given[CHECKS_VARIABLE]),
        test_every_days=_test_days(given[TEST_VARIABLE]),
    )


def _names(text: str) -> frozenset[str] | None:
    """The check names in `text`: separated by commas, or a JSON list, for a name that
    holds a comma. None when it is empty."""
    if not text:
        return None
    if text.startswith("["):
        try:
            listed = json.loads(text)
        except ValueError:
            listed = None
        if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
            raise ValueError(f"{CHECKS_VARIABLE} is no JSON list of check names")
    else:
        listed = text.split(",")
    names = frozenset(name.strip() for name in listed if name.strip())
    if not names:
        raise ValueError(f"{CHECKS_VARIABLE} names no check: leave it empty for all")
    return names


def _number(text: str, variable: str, least: int, most: int) -> int:
    if not (text.isascii() and text.isdigit() and least <= int(text[:9]) <= most):
        raise ValueError(f"{variable} must be a number from {least} to {most}")
    return int(text)


def _test_days(text: str) -> int:
    return _number(text, TEST_VARIABLE, 0, _MOST_TEST_DAYS) if text else TEST_EVERY_DAYS


def _webhook(given: dict[str, str]) -> WebhookSettings | None:
    """The webhook, refused when the agent could not post to it, or would post in plain
    text across the internet."""
    url, secret = given[URL_VARIABLE], given[SECRET_VARIABLE]
    if not url:
        if secret:
            raise ValueError(f"{URL_VARIABLE} is empty: there is no webhook to post to")
        return None
    try:
        host, scheme = httpx.URL(url).host, httpx.URL(url).scheme
    except httpx.InvalidURL:
        host = scheme = ""
    if scheme not in ("http", "https") or not host:
        raise ValueError(f"{URL_VARIABLE} is no http or https URL")
    if scheme == "http" and not is_internal_destination(host):
        raise ValueError(
            f"{URL_VARIABLE} must be an https URL: plain http is for this machine's "
            "own networks"
        )
    parts = urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    if len(path) >= _SHORTEST_HIDDEN_PATH:
        # What a client logs without the scheme and host is as good as the address.
        hide_in_logs([path])
    return WebhookSettings(url=url, secret=secret or None)


def _security(text: str, port: str) -> Security:
    match text.lower():
        case "":
            return "ssl" if port == "465" else "starttls"
        case "starttls" | "ssl" | "none" as named:
            return named
    raise ValueError(f"{SECURITY_VARIABLE} must be starttls, ssl or none")


def _mail(given: dict[str, str]) -> MailSettings | None:
    """The mail server, refused when a message could not be sent through it, or would
    go in plain text across the internet."""
    host = given[HOST_VARIABLE]
    if not host:
        for name in VARIABLES:
            if "_SMTP_" in name and given[name]:
                raise ValueError(f"{HOST_VARIABLE} is empty, and {name} is set")
        return None
    if any(c in host for c in "/@ ,") or not host.isascii() or not host.isprintable():
        raise ValueError(f"{HOST_VARIABLE} must be a mail server's name or address")
    security = _security(given[SECURITY_VARIABLE], given[PORT_VARIABLE])
    port = (
        _number(given[PORT_VARIABLE], PORT_VARIABLE, 1, 65535)
        if given[PORT_VARIABLE]
        else _PORTS[security]
    )
    if security == "none" and not is_internal_destination(host):
        raise ValueError(
            f"{SECURITY_VARIABLE} must be starttls or ssl: mail in plain text is for "
            "this machine's own networks"
        )
    user, password = given[USER_VARIABLE], given[PASSWORD_VARIABLE]
    if bool(user) != bool(password):
        raise ValueError(
            f"{USER_VARIABLE} and {PASSWORD_VARIABLE} go together: one of them is empty"
        )
    [sender, *more] = _addresses(given[FROM_VARIABLE], FROM_VARIABLE)
    if more:
        raise ValueError(f"{FROM_VARIABLE} must be one address")
    return MailSettings(
        host=host,
        port=port,
        security=security,
        sender=sender,
        to=_addresses(given[TO_VARIABLE], TO_VARIABLE),
        user=user or None,
        password=password or None,
    )


def _addresses(text: str, variable: str) -> tuple[str, ...]:
    """The mail addresses in `text`, separated by commas: plain ones, without a name."""
    found = tuple(dict.fromkeys(a.strip() for a in text.split(",") if a.strip()))
    if not found:
        raise ValueError(f"{variable} is empty: it needs a mail address")
    if len(found) > _MOST_RECIPIENTS:
        raise ValueError(f"{variable} holds more than {_MOST_RECIPIENTS} addresses")
    for address in found:
        name, _, domain = address.rpartition("@")
        plain = address.isascii() and address.isprintable()
        if not (plain and name and domain) or any(c in address for c in ' <>()[]:;"\\'):
            raise ValueError(
                f"{variable} must be plain mail addresses, separated by commas"
            )
    return found
