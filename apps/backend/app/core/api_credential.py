"""What a request that no API token authenticated is told: that it sent none, or that
the one it sent is not accepted.

Read from the credential's own form, never from a lookup: an unknown, a revoked and an
expired token get one answer, and a registration key is named as one by its prefix,
whether or not such a key exists.
"""

# How every registration key begins (`RegistrationKeyCoreService.generate_key`).
REGISTRATION_KEY_PREFIX = "luxswirl_rk_"

_MADE_IN = "Create an API token in My Account > API Tokens"

NO_TOKEN = (
    f"No API token was sent. Send one as 'Authorization: Bearer lsw_...'. {_MADE_IN}."
)
NOT_BEARER = (
    "An Authorization header was sent, but not as 'Authorization: Bearer lsw_...', "
    "so no API token was read from it."
)
TOKEN_REFUSED = (
    "The API token sent is not accepted: it is unknown, revoked or expired, or its "
    f"user may not sign in. {_MADE_IN}."
)
REGISTRATION_KEY_SENT = (
    "The credential sent is a LuxSwirl registration key, which registers monitoring "
    f"agents, not an API token. {_MADE_IN}."
)


def bearer_value(authorization: str | None) -> str:
    """The credential a bearer Authorization header carries; empty for none."""
    scheme, _, value = (authorization or "").strip().partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def refusal(authorization: str | None, sent: str) -> str:
    """Why the request was not authenticated.

    Args:
        authorization: The Authorization header, if one was sent.
        sent: The credential read from the request, empty when there was none.
    """
    if sent.startswith(REGISTRATION_KEY_PREFIX):
        return REGISTRATION_KEY_SENT
    if sent:
        return TOKEN_REFUSED
    scheme = (authorization or "").strip().lower()
    return NO_TOKEN if scheme in ("", "bearer") else NOT_BEARER
