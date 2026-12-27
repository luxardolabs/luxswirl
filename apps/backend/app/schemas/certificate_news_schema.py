"""What an SSL expiry alert has to tell of one certificate."""

from dataclasses import dataclass

from app.models.notification_log_model import NotificationLog


@dataclass(frozen=True)
class CertificateNews:
    """What there is to tell of a certificate near its expiry."""

    # What a row records it as: its band and the days it stands for.
    state_key: str
    # The newest row that told of it already; None when it is to be told of now.
    told: NotificationLog | None
    # Whether no other the reporting agents see expires sooner: resends are the worst's.
    is_worst: bool
