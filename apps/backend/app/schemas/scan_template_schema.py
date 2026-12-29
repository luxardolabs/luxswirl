"""Checks made from a network scan by template: which of its hosts and open ports get
which check, all in one call."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress, model_validator

from app.models.enum_model import CheckType
from app.schemas.base_schema import CheckTagList
from app.shared.jobs.network_scan import MAX_SCAN_PORTS

# What a scan can be asked to make: these three take their target from a host alone.
ScanMadeType = Literal["ping", "http", "tcp"]


class ScanRule(BaseModel):
    """The check that some of what a scan found gets. The first rule of a template that
    names a port takes it, so put a rule for one port before its category's."""

    model_config = ConfigDict(extra="forbid")

    category: Literal["host", "web", "ssh", "database", "other"] | None = Field(
        None,
        description="`host`: one ping check a host. Else each open port of the "
        "category, as the scan's own `categories` name it",
    )
    ports: list[Annotated[int, Field(ge=1, le=65535)]] | None = Field(
        None,
        min_length=1,
        max_length=MAX_SCAN_PORTS,
        description="In place of a category: these ports, wherever they are open",
    )
    check_type: ScanMadeType | None = Field(
        None,
        description="Left out: `ping` for hosts, `http` for the web category, `tcp` "
        "for the rest",
    )
    tags: CheckTagList = Field(
        default_factory=list[str], description="Tags besides the call's own"
    )
    interval_seconds: int | None = Field(None, gt=0, le=86400)
    timeout_seconds: int | None = Field(None, gt=0, le=300)
    retry_attempts: int | None = Field(None, ge=0, le=10)
    expected_status: int | None = Field(None, ge=100, le=599, description="http only")
    verify_ssl: bool | None = Field(None, description="http only")

    @property
    def makes(self) -> ScanMadeType:
        """The type of the checks it makes."""
        if self.check_type is not None:
            return self.check_type
        if self.category == "host":
            return "ping"
        return "http" if self.category == "web" else "tcp"

    @model_validator(mode="after")
    def _can_be_made(self) -> Self:
        if (self.category is None) == (self.ports is None):
            raise ValueError("A rule names a category or ports, one of the two")
        if (self.category == "host") != (self.makes == "ping"):
            raise ValueError("A ping check is made of a host, and of nothing else")
        web_alone = self.expected_status is not None or self.verify_ssl is not None
        if web_alone and self.makes != "http":
            raise ValueError("expected_status and verify_ssl are an http check's")
        return self


class ScanTemplate(BaseModel):
    """What to make of a scan, in one call."""

    model_config = ConfigDict(extra="forbid")

    rules: list[ScanRule] = Field(min_length=1, max_length=20)
    under_ping: bool = Field(
        True,
        description="Have each check of a port depend on its host's ping check, the one "
        "the agent has or the one made here, so that a dead host makes one notification",
    )
    named_by: Literal["hostname", "address"] = Field(
        "hostname",
        description="`hostname`: the reverse DNS name the scan found is the check's "
        "name and its target; a host without one, or whose name several hosts share, "
        "goes by its address. `address`: every host does",
    )
    hosts: list[IPvAnyAddress] | None = Field(
        None,
        min_length=1,
        max_length=1_000,
        description="Only these addresses of the scan",
    )


class ScanMadeCheck(BaseModel):
    """A check made from a scan, or one a dry run would make."""

    name: str
    check_type: CheckType
    target: str
    tags: list[str]
    depends_on: str | None
