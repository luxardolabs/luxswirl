"""What an SSL expiry alert says of the certificate a check's result describes."""

from app.core.certificate import certificate_in, days_left
from app.models.check_result_model import CheckResult
from app.notifications.news import CERTIFICATE_DETAIL


def certificate_detail(check_result: CheckResult) -> str | None:
    """What an SSL expiry alert found, in one line, or None without a cert."""
    cert = certificate_in(check_result.get_metrics())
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
