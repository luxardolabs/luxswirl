"""
A notification provider's config as the audit log keeps it.

A config is where a provider's credentials are, and no list of secret key names
finds them all: an SMTP username can be the account's API token, a header of any
name can carry one, and a webhook URL's path can be one. So only the fields known
to hold no secret are kept, a URL is cut to its scheme and host, and every other
field, a misspelt or future one included, is hidden.
"""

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
