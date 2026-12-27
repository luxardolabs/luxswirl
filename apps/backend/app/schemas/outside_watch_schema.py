"""The address told that the server is alive, as it is set and as it is read."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.base_schema import StorableText

# At most a day: the calls are what somebody waits for.
MAX_CALL_MINUTES = 1440


class OutsideWatchUpdate(BaseModel):
    """Set the address, or change how often it is called."""

    model_config = ConfigDict(extra="forbid")

    url: StorableText | None = Field(
        None,
        max_length=2048,
        description="The http or https address to POST to: a Healthchecks.io check, or "
        "a heartbeat of another LuxSwirl. Needed the first time; left out, the one set "
        "stays. It is a credential, and is never shown again",
    )
    interval_minutes: int | None = Field(
        None, ge=1, le=MAX_CALL_MINUTES, description="How often to call it; 5 at first"
    )
    is_enabled: bool | None = Field(None, description="Whether to call it")


class OutsideWatchState(BaseModel):
    """What is known of the calls that say the server is alive."""

    configured: bool = Field(description="An address is set")
    is_enabled: bool = False
    address: str | None = Field(None, description="Its scheme, host and port alone")
    interval_minutes: int | None = None
    last_called_at: datetime | None = None
    last_answered_at: datetime | None = Field(
        None, description="When a call was last taken"
    )
    last_error: str | None = Field(None, description="Why the last call failed")
    held_back: str | None = Field(
        None,
        description="Why it is not called now: something keeps LuxSwirl from telling "
        "anybody anything, and the silence is what tells of it",
    )


class OutsideCallResult(BaseModel):
    """How a call asked for now went."""

    success: bool
    error: str | None = None
    would_be_held_back: str | None = Field(
        None, description="Why the server would not make this call by itself now"
    )
