"""A mail that is written already when a provider is given it."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ReadyMail:
    """A mail that tells of no one check: a summary report. Its `id` is the same at every
    attempt to deliver it."""

    id: UUID
    subject: str
    text: str
    html: str
