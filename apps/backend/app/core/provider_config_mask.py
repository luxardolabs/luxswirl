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
    if key == "hostname" and isinstance(value, str) and set(value) & set("@/"):
        return HIDDEN  # a URL where a name belongs, its userinfo perhaps in it
    if value is None or (
        key in SHOWN_FIELDS and isinstance(value, str | int | float | bool)
    ):
        return value
    return HIDDEN


def shown_provider_config(config: dict[str, Any]) -> dict[str, Any]:
    """`config` as an answer shows it: a field not known to hold no secret is
    hidden, and a URL is cut to its scheme and host, `/***` standing for the rest."""
    return {key: _shown_field(key, value) for key, value in config.items()}


def _shown_field(key: str, value: object) -> object:
    if value in ("", {}):
        return value
    if key in URL_FIELDS and value is not None:
        origin = endpoint_origin(value)
        if origin == HIDDEN or value in (origin, f"{origin}/"):
            return value if origin != HIDDEN else HIDDEN
        return f"{origin}/{HIDDEN}"
    return _audited_field(key, value)


def with_stored_secrets(
    sent: dict[str, Any], stored: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """`sent` with each value an answer had hidden put back from `stored`, so a
    config read, edited and sent back keeps its secrets; and the fields kept so.

    Raises:
        ValueError: A hidden value has none stored to stand for.
    """
    shown = shown_provider_config(stored)
    whole = dict(sent)
    kept = []
    for key, value in sent.items():
        if not _is_hidden(key, value):
            continue
        if key not in shown or value != shown[key]:
            raise ValueError(f"{key} is hidden here: send its real value")
        whole[key] = stored[key]
        kept.append(key)
    return whole, sorted(kept)


def _is_hidden(key: str, value: object) -> bool:
    if key in HEADER_FIELDS:
        # An object, or one as text, with a value left hidden.
        if isinstance(value, dict):
            return HIDDEN in value.values()
        return isinstance(value, str) and (value == HIDDEN or f'"{HIDDEN}"' in value)
    if not isinstance(value, str):
        return False
    return value == HIDDEN or (key in URL_FIELDS and HIDDEN in value)
