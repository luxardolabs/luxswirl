"""
A notification provider's config as the audit log and the admin API's answers
show it.

A config is where a provider's credentials are, and no list of secret key names
finds them all: an SMTP username can be the account's API token, a header of any
name can carry one, and a webhook URL's path can be one. So only the fields known
to hold no secret are kept, a URL is cut to its scheme and host, and every other
field, a misspelt or future one included, is hidden.
"""

from typing import Any

from app.core.target_origin import target_origin

HIDDEN = "***"

# A field holding an endpoint's URL, whose path or query can be its credential.
URL_FIELDS = frozenset({"post_url"})
# A field whose keys are free names and whose values can each be a credential.
HEADER_FIELDS = frozenset({"additional_headers"})
# The fields that hold no secret, of every provider type.
SHOWN_FIELDS = frozenset(
    {
        "bcc",
        "cc",
        "custom_subject",
        "from_email",
        "hostname",
        "ignore_tls_error",
        "port",
        "request_body_preset",
        "security",
        "timeout",
        "timeout_seconds",
        "to_email",
        "verify_ssl",
    }
)


def endpoint_origin(value: object) -> str | None:
    """An endpoint's URL cut to its scheme, host and port; hidden when it is no
    URL, since a secret pasted alone reads as a host name."""
    if value is None:
        return None
    if isinstance(value, str) and "://" in value:
        return target_origin(value)
    return HIDDEN


def audited_provider_config(config: object) -> object:
    """`config` with every field hidden that is not known to hold no secret.

    One that is not an object (a client sending it as JSON text) is hidden whole.
    """
    if config is None:
        return None
    if not isinstance(config, dict):
        return HIDDEN
    return {key: _audited_field(key, value) for key, value in config.items()}


def _audited_field(key: object, value: object) -> object:
    if key in URL_FIELDS:
        return endpoint_origin(value)
    if value is None or (
        key in SHOWN_FIELDS and isinstance(value, str | int | float | bool)
    ):
        return value
    return HIDDEN


# The fields that say where a provider connects. A secret kept from the stored
# config goes only where it went before.
DESTINATION_FIELDS = ("post_url", "hostname", "port", "security")


def shown_provider_config(config: dict[str, Any]) -> dict[str, Any]:
    """`config` as an answer shows it: a field not known to hold no secret is
    hidden, and a URL is cut to its scheme and host, `/***` standing for the rest."""
    return {key: _shown_field(key, value) for key, value in config.items()}


def _shown_field(key: str, value: object) -> object:
    if key in URL_FIELDS and value is not None:
        origin = endpoint_origin(value)
        if origin == HIDDEN or value in (origin, f"{origin}/"):
            return origin
        return f"{origin}/{HIDDEN}"
    return _audited_field(key, value)


def with_stored_secrets(sent: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    """`sent` with each value an answer had hidden put back from `stored`, so a
    config read, edited and sent back keeps its secrets.

    Raises:
        ValueError: A hidden value has none stored to stand for, or the config
            would send a kept one somewhere else.
    """
    shown = shown_provider_config(stored)
    kept = {
        key
        for key, value in sent.items()
        if _is_hidden(value) and value == shown.get(key)
    }
    whole = {key: stored[key] if key in kept else value for key, value in sent.items()}
    for key, value in whole.items():
        if key not in kept and _is_hidden(value):
            raise ValueError(f"{key} is hidden here: send its real value")
    if kept and any(
        str(whole.get(field)) != str(stored.get(field)) for field in DESTINATION_FIELDS
    ):
        raise ValueError(
            f"{', '.join(sorted(kept))} must be sent in full when "
            f"{', '.join(DESTINATION_FIELDS)} change"
        )
    return whole


def _is_hidden(value: object) -> bool:
    if isinstance(value, dict):
        return any(_is_hidden(item) for item in value.values())
    return isinstance(value, str) and (
        value == HIDDEN or ("://" in value and value.endswith(f"/{HIDDEN}"))
    )
