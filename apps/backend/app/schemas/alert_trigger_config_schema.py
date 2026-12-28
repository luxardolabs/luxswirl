"""
The shape of an alert's `trigger_config`, per trigger type.

Alert evaluation reads these keys and compares their values, so a value of the
wrong type (a count sent as a string) would raise there, for every alert on
the check. A config the admin API stores is validated against its trigger type
here first, and stored in this normal form.
"""

from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from app.core.liveness import MAX_MISSED_INTERVALS
from app.models.enum_model import AlertTriggerType, CheckType, PlatformProblemKind
from app.schemas.base_schema import StorableText

_STRICT = ConfigDict(extra="forbid", strict=True)


class CheckFilters(BaseModel):
    """Which checks a global alert covers: those that match every filter given, as
    each check is now. An empty filter is not given. A non-global alert covers its
    own list of checks and reads no filter."""

    model_config = ConfigDict(extra="forbid")

    agent_ids: list[UUID] | None = Field(
        None, max_length=1000, description="Checks that belong to one of these agents"
    )
    check_types: list[CheckType] | None = Field(
        None, max_length=50, description="Checks of one of these types"
    )
    check_names: list[StorableText] | None = Field(
        None,
        max_length=100,
        description="Checks whose name matches one of these; * and ? are wildcards",
    )
    tags: list[StorableText] | None = Field(
        None, max_length=100, description="Checks that have all of these tags"
    )
    exclude_tags: list[StorableText] | None = Field(
        None, max_length=100, description="Leave out checks that have any of these tags"
    )

    @property
    def summary(self) -> str:
        """The filters given, in words; empty when there are none."""
        given = []
        if self.tags:
            given.append(f"every tag of {', '.join(self.tags)}")
        if self.exclude_tags:
            given.append(f"no tag of {', '.join(self.exclude_tags)}")
        if self.check_types:
            given.append(f"type {' or '.join(self.check_types)}")
        if self.check_names:
            given.append(f"name like {' or '.join(self.check_names)}")
        if self.agent_ids:
            named = len(self.agent_ids)
            given.append(
                f"on {'the agent' if named == 1 else f'one of {named} agents'} it names"
            )
        return "; ".join(given)


class StatusChangeConfig(BaseModel):
    """`status_change` and `repeated_failure`: fire on a status after N in a row."""

    model_config = _STRICT

    on_status: list[Literal["error", "success"]] = Field(
        ["error"],
        min_length=1,
        description="error is down, success is up; must hold error",
    )
    consecutive_failures: int = Field(
        1, ge=1, le=100, description="How many failures in a row before it fires"
    )
    check_filters: CheckFilters | None = None

    @field_validator("on_status")
    @classmethod
    def _fires_on_a_failure(cls, value: list[str]) -> list[str]:
        """An alert follows an outage and its end: one that never fires on the
        outage has no end to tell of."""
        if "error" not in value:
            raise ValueError(
                'must hold "error"; notify_on_recovery tells when the check is up again'
            )
        return value


class ThresholdConfig(BaseModel):
    """`threshold`: fire when a check's latency crosses `value`, or, with
    `check_limit`, each check's own `latency_warn_ms`: when it is degraded."""

    model_config = _STRICT

    metric: Literal["latency_ms"] = "latency_ms"
    operator: Literal[">", ">=", "<", "<=", "=="] = ">"
    value: float | None = Field(None, description="In milliseconds")
    check_limit: Literal[True] | None = Field(
        None,
        description="In place of value: tell of each check that is degraded, up and "
        "over its own latency_warn_ms. One with no such limit is never told of",
    )
    check_filters: CheckFilters | None = None

    @model_validator(mode="after")
    def _one_limit(self) -> Self:
        if (self.value is None) == (self.check_limit is None):
            raise ValueError("send value, or check_limit, one of the two")
        if self.check_limit and self.operator != ">":
            raise ValueError('check_limit is a limit to be over: its operator is ">"')
        return self


class SslCertExpiryConfig(BaseModel):
    """`ssl_cert_expiry`: fire as a certificate nears expiry, once per threshold."""

    model_config = _STRICT

    days_thresholds: list[int] = Field(
        [30],
        min_length=1,
        max_length=10,
        description="Days before expiry to fire at, each from 1 to 365",
    )
    check_filters: CheckFilters | None = None


class SilenceConfig(BaseModel):
    """`no_data` and `agent_offline`: fire after N missed intervals."""

    model_config = _STRICT

    missed_intervals: int = Field(3, ge=1, le=MAX_MISSED_INTERVALS)
    check_filters: CheckFilters | None = None


class PlatformHealthConfig(BaseModel):
    """`platform_health`: which problems of LuxSwirl's own it tells of."""

    model_config = _STRICT

    # Read leniently as text: JSON has no enum.
    conditions: list[Annotated[PlatformProblemKind, Field(strict=False)]] = Field(
        default_factory=lambda: list(PlatformProblemKind),
        min_length=1,
        max_length=len(PlatformProblemKind),
        description="What it tells of; every condition when left out",
    )

    @field_validator("conditions")
    @classmethod
    def _each_once(cls, value: list[PlatformProblemKind]) -> list[PlatformProblemKind]:
        return [kind for kind in PlatformProblemKind if kind in value]


def tells_of_a_failure(config: dict[str, Any] | None) -> bool:
    """Whether a stored alert on a check's status fires on a failure. One saved now must;
    one stored before may fire on something else alone."""
    return "error" in (config or {}).get("on_status", ["error"])


def platform_conditions(
    config: dict[str, Any] | None,
) -> frozenset[PlatformProblemKind]:
    """The conditions a stored platform_health alert watches. One a later release
    stored that this does not know is passed over; none at all watches nothing."""
    stored = (config or {}).get("conditions", list(PlatformProblemKind))
    if not isinstance(stored, list):
        return frozenset()
    return frozenset(kind for kind in PlatformProblemKind if kind in stored)


_BY_TYPE: dict[AlertTriggerType, type[BaseModel]] = {
    AlertTriggerType.STATUS_CHANGE: StatusChangeConfig,
    AlertTriggerType.REPEATED_FAILURE: StatusChangeConfig,
    AlertTriggerType.THRESHOLD: ThresholdConfig,
    AlertTriggerType.SSL_CERT_EXPIRY: SslCertExpiryConfig,
    AlertTriggerType.NO_DATA: SilenceConfig,
    AlertTriggerType.AGENT_OFFLINE: SilenceConfig,
    AlertTriggerType.PLATFORM_HEALTH: PlatformHealthConfig,
}


def trigger_config_json_schema() -> dict[str, Any]:
    """The JSON Schema of a `trigger_config`: one of the shapes above, each saying
    which trigger types take it, with their shared definitions under `$defs`."""
    shapes = StatusChangeConfig | ThresholdConfig | SslCertExpiryConfig | SilenceConfig
    schema = TypeAdapter[Any](shapes).json_schema()
    schema["description"] = "The trigger_type's settings, in that type's own shape"
    return schema


def normalized_trigger_config(
    trigger_type: AlertTriggerType, config: dict[str, Any]
) -> dict[str, Any]:
    """`config` validated against `trigger_type`, in the form evaluation reads.

    Raises:
        ValueError: The config does not fit the trigger type; the message names
            the field and the reason.
    """
    try:
        parsed = _BY_TYPE[trigger_type].model_validate(config)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "trigger_config"
        raise ValueError(
            f"trigger_config for {trigger_type.value}: {where}: {first['msg']}"
        ) from None
    if isinstance(parsed, SslCertExpiryConfig) and any(
        not 1 <= days <= 365 for days in parsed.days_thresholds
    ):
        raise ValueError(
            "trigger_config for ssl_cert_expiry: days_thresholds: each from 1 to 365"
        )
    return parsed.model_dump(mode="json", exclude_none=True)
