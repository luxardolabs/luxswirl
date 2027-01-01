"""When this server process began: before it, no call of a job, and no heartbeat or
result of an agent, could reach it."""

from app.core.datetime_utils import utc_now

STARTED_AT = utc_now()
