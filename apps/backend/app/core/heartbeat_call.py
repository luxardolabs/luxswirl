"""One call of a heartbeat, as whoever answers its address hands it over.

`HeartbeatCoreService.take_call` takes it, whichever address the job called.
"""

from dataclasses import dataclass
from uuid import UUID

from app.core.job_output import LastBytes
from app.models.enum_model import HeartbeatCallKind


@dataclass(frozen=True, kw_only=True)
class HeartbeatCall:
    """What a job said, and where the call came from."""

    kind: HeartbeatCallKind
    # Of a call of kind `exit` alone: 0 is a good end, 1 to 255 a failure.
    exit_status: int | None = None
    # The end of what it sent, masked already (`core/job_output.py`).
    text: str | None = None
    # The same, not masked yet: that is work, and is left until the text is asked for.
    sent: LastBytes | None = None
    # Whether all it sent was read: of one cut off, nothing says what it lacks.
    text_whole: bool = True
    # The id that a start and its end share, for runs that overlap.
    run_id: UUID | None = None
    source_address: str | None = None
    user_agent: str | None = None

    @property
    def says_something(self) -> bool:
        """Whether the job sent anything with it."""
        return self.text is not None or bool(self.sent and self.sent.anything)

    def read_text(self) -> str | None:
        """The end of what it sent, masked."""
        return self.sent.text() if self.text is None and self.sent else self.text

    @property
    def ends_a_run(self) -> bool:
        """Whether it says that the job ended: a start and a note do not."""
        return self.kind not in (HeartbeatCallKind.START, HeartbeatCallKind.LOG)

    @property
    def failed(self) -> bool:
        """Whether the job itself said that it failed."""
        return self.kind is HeartbeatCallKind.FAIL or bool(
            self.kind is HeartbeatCallKind.EXIT and self.exit_status
        )
