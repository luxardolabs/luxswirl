"""The check a bulk-create request asks for, once its URL is classified and named."""

import re
from urllib.parse import ParseResult, urlparse, urlsplit

from app.core.check_port import tcp_target
from app.models.enum_model import CheckType
from app.schemas.check_schema import (
    DEFAULT_RETRY_INTERVAL_SECONDS,
    BulkCheckCreateRequest,
    CheckCreate,
)

_HOST_AND_PORT = re.compile(r"[A-Za-z0-9.-]+:([0-9]{1,5})(?:[/?#][^@]*)?")


def names_host_and_port(url: str) -> bool:
    """Whether `url`, which has no scheme, is a `host:port` with or without a path, whose
    host a parser reads as a scheme. Never with an `@` in it: `user:8080@host` and
    `user:80/pw@host` are a user and a password."""
    found = _HOST_AND_PORT.fullmatch(url)
    return found is not None and 0 < int(found[1]) < 65536


def bulk_target(check_type: str, url: str) -> str:
    """The target the check of a bulk item's `url` connects to.

    The scheme of a ping or dns URL only names the check type, so its host alone is
    the target, and a tcp URL names a `host:port`. An http or database check's
    target is the URL.

    Raises:
        ValueError: A ping or dns URL that holds more than a host, or a json one,
            whose check cannot be made from a URL. The message quotes nothing of it.
        ValidationException: A tcp URL that is no host and port (`tcp_target`): a
            path can hold a credential, so it is refused, not dropped.
    """
    if check_type == CheckType.TCP:
        return tcp_target(url, None)
    if check_type == CheckType.JSON:
        raise ValueError(
            "A json check needs a JSON path and an expected value: make it on its own"
        )
    if check_type not in (CheckType.PING, CheckType.DNS):
        return url
    # The URL parsed when it was classified; its port is read as text, since one
    # that is no number raises.
    parts = urlsplit(url)
    named = parts.netloc.rpartition("]")[2] if "[" in parts.netloc else parts.netloc
    rest = (parts.path.strip("/"), parts.query, parts.fragment)
    if not parts.hostname or any(rest) or not {"@", ":"}.isdisjoint(named):
        raise ValueError(
            f"A {check_type} check's URL is {check_type}:// and a host alone"
        )
    return parts.hostname


def bulk_check_create(
    req: BulkCheckCreateRequest, check_type: str, url: str, display_name: str
) -> CheckCreate:
    """`req`'s settings as the check it makes: `check_type` and `url` from the
    URL's classification, `display_name` the unused name chosen for it."""
    return CheckCreate(
        display_name=display_name,
        check_type=CheckType(check_type),
        target=bulk_target(check_type, url),
        interval_seconds=req.interval_seconds,
        timeout_seconds=req.timeout_seconds or 10,
        enabled=req.enabled,
        tags=req.tags,
        expected_status=req.expected_status,
        accepted_statuses=req.accepted_statuses,
        assertions=req.assertions,
        keep_failed_answer=req.keep_failed_answer,
        http_method=req.http_method,
        verify_ssl=req.verify_ssl,
        resend_notification_after=req.resend_notification_after,
        latency_warn_ms=req.latency_warn_ms,
        latency_fail_ms=req.latency_fail_ms,
        retry_attempts=req.retry_attempts,
        # Unset takes CheckCreate's own default, as the single form does.
        retry_interval_seconds=(
            DEFAULT_RETRY_INTERVAL_SECONDS
            if req.retry_interval_seconds is None
            else req.retry_interval_seconds
        ),
    )


def classify_bulk_url(url: str) -> tuple[str, str, ParseResult]:
    """A bulk-import URL's check type, the URL to monitor, and its parts.

    The check type comes from the scheme ("http" for both http:// and
    https://); a URL with no scheme, a port or not, is taken as https.
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https"):
            return "http", url, parsed
        if not parsed.scheme:
            full_url = f"https://{url}"
            return "http", full_url, urlparse(full_url)
    except ValueError:
        # The parser's own message quotes what it refused.
        raise ValueError("The URL could not be parsed") from None
    try:
        CheckType(parsed.scheme)
    except ValueError:
        if names_host_and_port(url):
            return "http", f"https://{url}", urlparse(f"https://{url}")
        # What reads as a scheme can be a user (`user:pw@db`), and the error quotes it.
        raise ValueError("The URL's scheme is no check type") from None
    return parsed.scheme, url, parsed  # tcp, etc.
