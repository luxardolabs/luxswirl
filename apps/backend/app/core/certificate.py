"""The certificate a check result describes, and which of an SSL expiry alert's
states it is in.

An agent chooses the shape of a result's metrics, so nothing in them is taken as
read: what is no certificate is none, and an expiry that is no number is unreadable.

A warning's log row records the band and the day the certificate it told of expires
(`ssl:lte:30:20270115`), so that each is told of once. One renewed within its band, never
safe, goes on under the warning it had: the row then names each day it stands for
(`ssl:lte:30:20270115,20270119`). A row of an earlier release has the band alone.
"""

from datetime import date, datetime, timedelta
from typing import Any, NamedTuple

from app.core.alert_state import CERTIFICATE_SAFE
from app.core.ssl_expiry import read_expiry

# A certificate whose expiry cannot be read, as an alert's log rows record it.
CERTIFICATE_UNREADABLE = "ssl:unknown"
# One within a number of days of its expiry: the band follows.
CERTIFICATE_BAND = "ssl:lte:"
DEFAULT_DAYS = 30


def certificate_in(metrics: Any) -> dict[str, Any]:
    """The certificate a result's metrics describe, empty when they describe none."""
    found = metrics
    for key in ("response", "ssl_certificate"):
        found = found.get(key) if isinstance(found, dict) else None
    return found if isinstance(found, dict) else {}


def days_left(certificate: dict[str, Any]) -> int | float | None:
    """The days until the certificate expires, or None when they are no number."""
    days = certificate.get("days_until_expiration")
    if isinstance(days, bool) or not isinstance(days, int | float):
        return None
    return days


def warning_days(config: dict[str, Any] | None) -> list[int]:
    """The days before expiry an alert warns at, fewest first. A config with one
    `days_threshold` is read as that one."""
    config = config or {}
    return sorted(
        config.get("days_thresholds") or [config.get("days_threshold", DEFAULT_DAYS)]
    )


def certificate_state(days: int | float | None, config: dict[str, Any] | None) -> str:
    """The state of a certificate with `days` left: the tightest band it is in, safe
    outside them all, unreadable with none."""
    if days is None:
        return CERTIFICATE_UNREADABLE
    for band in warning_days(config):
        if days <= band:
            return f"{CERTIFICATE_BAND}{band}"
    return CERTIFICATE_SAFE


def band_of(state: str) -> int:
    """The days of the band a state names; 0 for a state that names none."""
    band = state.removeprefix(CERTIFICATE_BAND)
    return int(band) if band != state and band.isdecimal() else 0


# How far off an expiry is read as: a date a century away says no more than that.
_FARTHEST_DAYS = 36_500


def expiry_day(
    certificate: dict[str, Any], days: int | float, seen_at: datetime
) -> date:
    """The day the certificate expires: by its own date, else by the days it had left
    as the agent saw it at `seen_at`."""
    expires_at = read_expiry(certificate.get("expiration_date"))
    if expires_at is not None:
        return expires_at.date()
    near = max(-_FARTHEST_DAYS, min(days, _FARTHEST_DAYS))
    return (seen_at + timedelta(days=near)).date()


def same_expiry(one: date, other: date) -> bool:
    """Whether two readings can be of one certificate: the days left are whole, so
    they can differ by a day."""
    return abs(one - other) <= timedelta(days=1)


# How many expiry days a row names, the newest: a row's state is 64 characters.
_MOST_DAYS = 5


class CertificateWarning(NamedTuple):
    """What a log row that warned of a certificate records."""

    # The band it was in, or unreadable.
    state: str
    # The days its certificates expire, the one first told of and those that took its
    # place within the band; empty on a row of an earlier release, and an unreadable one.
    expires: tuple[date, ...] = ()

    def recorded(self) -> str:
        """It as a row's state."""
        days = ",".join(f"{day:%Y%m%d}" for day in self.expires[-_MOST_DAYS:])
        return f"{self.state}:{days}" if days else self.state

    def tells_of(self, other: CertificateWarning) -> bool:
        """Whether it told of the certificate `other` warns of, in that one's band or
        a tighter one."""
        if not self.expires or not other.expires:
            return self.state == other.state
        return band_of(self.state) <= band_of(other.state) and self.same_as(other)

    def same_as(self, other: CertificateWarning) -> bool:
        """Whether the two name one certificate, whatever bands they are in."""
        return any(
            same_expiry(mine, its) for mine in self.expires for its in other.expires
        )


def read_warning(recorded: str) -> CertificateWarning:
    """What a row whose state is `recorded` (`warned_of`) warned of."""
    if not recorded.startswith(CERTIFICATE_BAND):
        return CertificateWarning(recorded)
    band, _, days = recorded.removeprefix(CERTIFICATE_BAND).partition(":")
    try:
        expires = tuple(date.fromisoformat(day) for day in days.split(",") if day)
    except ValueError:
        expires = ()
    return CertificateWarning(CERTIFICATE_BAND + band, expires)


def warned_of(state: str | None) -> bool:
    """Whether a recorded state is a warning: a band, or an unreadable expiry."""
    return state is not None and (
        state.startswith(CERTIFICATE_BAND) or state == CERTIFICATE_UNREADABLE
    )
