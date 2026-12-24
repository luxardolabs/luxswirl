"""
A notification provider's config, read by the types its schema declares.

A config arrives from the web form, the admin API and MCP, and rows saved before
these rules hold whatever they were given, so nothing past here reads a raw
value: text where a flag belongs would be a file the TLS library opens
(`verify_ssl`), or a word that is true because it is not empty
(`ignore_tls_error: "false"`).
"""

import json
import math
import re
from typing import Any

from app.core.mail_address import find_address, read_addresses
from app.shared.logger import get_logger

logger = get_logger("luxswirl.notifications.config")

_FLAGS = {
    "true": True,
    "on": True,
    "yes": True,
    "1": True,
    "false": False,
    "off": False,
    "no": False,
    "0": False,
}
_WHOLE = re.compile(r"[+-]?[0-9]{1,18}")


class ConfigFieldError(ValueError):
    """A config field that cannot be read. Its message is the app's own: it
    names the field and what it takes, never the value, which can be a
    credential."""


def _flag(name: str, value: object, field: dict[str, Any], stored: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | str):
        flag = _FLAGS.get(str(value).strip().lower()) if _short(value) else None
        if flag is not None:
            return flag
    raise ConfigFieldError(f"{name} must be true or false")


def _short(value: int | str) -> bool:
    """Whether `value` could be a flag's word (a number of any length is not
    turned into text to find out)."""
    return value in (0, 1) if isinstance(value, int) else len(value) < 100


def _whole(name: str, value: object, field: dict[str, Any], stored: bool) -> int:
    low: int = field["min"]
    high: int = field["max"]
    refused = ConfigFieldError(f"{name} must be a whole number from {low} to {high}")
    if isinstance(value, bool):
        raise refused
    if isinstance(value, str) and _WHOLE.fullmatch(value.strip()):
        value = int(value)
    # A fraction was taken before these rules, so a stored one is cut to whole.
    if (
        isinstance(value, float)
        and math.isfinite(value)
        and (stored or value.is_integer())
    ):
        value = int(value)
    if not isinstance(value, int):
        raise refused
    if low <= value <= high:
        return value
    if stored:
        return low if value < low else high
    raise refused


def _text(name: str, value: object, field: dict[str, Any], stored: bool) -> str:
    if isinstance(value, float | int) and not isinstance(value, bool):
        try:
            value = str(value)
        except ValueError:  # more digits than Python writes out
            raise ConfigFieldError(f"{name} is too long") from None
    if not isinstance(value, str):
        raise ConfigFieldError(f"{name} must be text")
    if field.get("single_line") and value.splitlines() != [value]:
        if not stored:
            raise ConfigFieldError(f"{name} must be one line")
        value = " ".join(value.split())
    return value


def _addresses(name: str, value: object, field: dict[str, Any], stored: bool) -> str:
    """Mail addresses separated by commas; one alone for a `single_address`
    field. A stored value keeps those mail can be sent to, and a stored
    `single_address` the one found in it, however it was written: a release that
    did not read it sent mail with it."""
    text = _text(name, value, {**field, "single_line": True}, stored)
    addresses, every_one = read_addresses(text)
    single = bool(field.get("single_address"))
    if every_one and not (single and len(addresses) > 1):
        return text
    if stored and single and not addresses and (found := find_address(text)):
        addresses = [found]
    if stored and addresses:
        logger.warning(
            "Stored provider setting partly usable, what is no address left out",
            extra={"field": name},
        )
        return ", ".join(str(a) for a in (addresses[:1] if single else addresses))
    raise ConfigFieldError(
        f"{name} must be one email address"
        if single
        else f"{name} must be email addresses separated by commas, a name with a "
        "comma in it quoted"
    )


def _choice(name: str, value: object, field: dict[str, Any], stored: bool) -> object:
    choices = [option["value"] for option in field["options"]]
    if value not in choices:
        raise ConfigFieldError(f"{name} must be one of: {', '.join(choices)}")
    return value


def _object(name: str, value: object, field: dict[str, Any], stored: bool) -> object:
    """A JSON object sent as text is read; anything else is left as it is for
    the provider's own rule, which refuses it."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError, RecursionError:
            return value
    return value


_READERS = {
    "boolean": _flag,
    "integer": _whole,
    "string": _text,
    "password": _text,
    "email": _addresses,
    "select": _choice,
    "json": _object,
}


def read_config(
    schema: dict[str, dict[str, Any]], config: object, *, stored: bool
) -> dict[str, Any]:
    """
    `config` with each field the schema declares read as its type.

    A blank field (null, or text that is all spaces) is absent, so its default
    applies. A field the schema does not declare is kept as it is, but for
    `custom_message`, which no form shows and must be text.

    Args:
        schema: The provider type's config schema
        config: The config as given
        stored: It is a saved provider's, to be used as well as it can be: a
            number out of range is brought into it, and an optional field that
            cannot be read takes its default, with a warning. A required field
            is never guessed.

    Returns:
        The config, typed

    Raises:
        ConfigFieldError: A field cannot be read (`stored`: a required one).
    """
    if not isinstance(config, dict):
        raise ConfigFieldError("The configuration must be an object")
    read: dict[str, Any] = {}
    for name, value in config.items():
        field = schema.get(name)
        if field is None:
            if name != "custom_message" or value is None or isinstance(value, str):
                read[name] = value
            elif stored:
                logger.warning(
                    "Stored provider setting not usable, left out",
                    extra={"field": name},
                )
            else:
                raise ConfigFieldError(f"{name} must be text")
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        try:
            read[name] = _READERS[field["type"]](name, value, field, stored)
        except ConfigFieldError as e:
            if not stored or field.get("required"):
                raise
            logger.warning(
                "Stored provider setting not usable, its default used instead",
                extra={"field": name, "error": e},
            )
            if "default" in field:
                read[name] = field["default"]
    return read


def require_fields(config: dict[str, Any], *names: str) -> None:
    """
    Raises:
        ConfigFieldError: `config` lacks one of `names`.
    """
    for name in names:
        if name not in config:
            raise ConfigFieldError(f"missing required field: {name}")
