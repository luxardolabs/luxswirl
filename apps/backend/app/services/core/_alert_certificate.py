"""What a check's result says of the certificate it saw, as an SSL expiry alert reads it.

An agent chooses the shape of a result's metrics, so nothing in them is taken as read.
"""

from typing import Any

from app.models.check_result_model import CheckResult
from app.notifications.news import CERTIFICATE_DETAIL


def certificate_of(check_result: CheckResult) -> dict[str, Any]:
    """The certificate the result's metrics describe, empty when they describe
    none: an agent chooses their shape, so nothing in them is taken as read."""
    found: Any = check_result.get_metrics()
    for key in ("response", "ssl_certificate"):
        found = found.get(key) if isinstance(found, dict) else None
    return found if isinstance(found, dict) else {}


def days_left(certificate: dict[str, Any]) -> int | float | None:
    """The days until the certificate expires, or None when they are no number."""
    days = certificate.get("days_until_expiration")
    if isinstance(days, bool) or not isinstance(days, int | float):
        return None
    return days


def certificate_detail(check_result: CheckResult) -> str | None:
    """What an SSL expiry alert found, in one line, or None without a cert."""
    cert = certificate_of(check_result)
    if not cert:
        return None
    days = days_left(cert)
    if days is None:
        return (
            f"{CERTIFICATE_DETAIL}expiry could not be read "
            f"(reported as {cert.get('expiration_date')!r})"
        )
    if days < 0:
        return f"{CERTIFICATE_DETAIL}expired {-days} day{'s' if days != -1 else ''} ago"
    if days == 0:
        return f"{CERTIFICATE_DETAIL}expires today"
    return f"{CERTIFICATE_DETAIL}expires in {days} day{'s' if days != 1 else ''}"
