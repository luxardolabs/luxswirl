"""What a network scan found that no check watches, and the parents suggested for checks
that watch one machine."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.enum_model import CheckType

# The most hosts, or checks of one list, an answer holds.
MAX_LISTED = 1_000
# The most checks named beside one host or port.
NEAR_LISTED = 10


class NearCheck(BaseModel):
    """A check that may be on what a scan found, and does not count as watching it."""

    check_id: UUID
    name: str
    agent_id: UUID
    why: Literal["disabled", "other_agent", "name"] = Field(
        description="`disabled`: it is switched off. `other_agent`: it runs on another "
        "agent, for which the same address can be another machine. `name`: its target "
        "is a name that may be this host's, and nothing says so"
    )


# The category of a port (`PORT_CATEGORIES`, and the rest).
ScanCategory = Literal["web", "ssh", "database", "other"]


class UnwatchedPort(BaseModel):
    """An open port no check of the agent's connects to."""

    port: int
    category: ScanCategory
    near: list[NearCheck] = Field(
        description=f"The first {NEAR_LISTED} checks that may be on it"
    )


class HostGap(BaseModel):
    """A host the scan found, with what is not watched on it."""

    ip: str | None
    hostname: str | None
    watched: bool = Field(description="Whether any check of the agent's reaches it")
    has_ping_check: bool
    watched_ports: list[int]
    unwatched_ports: list[UnwatchedPort]
    near: list[NearCheck] = Field(
        description=f"The first {NEAR_LISTED} checks that may reach it, for a host "
        "with none"
    )


class ScanCoverage(BaseModel):
    """What a completed network scan found, against the checks that run on its agent."""

    job_id: UUID
    agent_id: UUID | None
    completed_at: datetime | None
    hosts_found: int
    hosts_unwatched: int = Field(description="Hosts no check reaches at all")
    ports_found: int
    ports_unwatched: int
    hosts: list[HostGap] = Field(
        description="Each host with a gap, those no check reaches first"
    )
    hosts_not_listed: int
    hosts_not_tried: int = Field(description="Addresses the scan had no time to ask")
    hosts_with_ports_not_tried: int
    compared: str = Field(description="What was compared, and what cannot be known")


class SuggestedDependent(BaseModel):
    """A check with no parent that is on the machine a ping check pings."""

    check_id: UUID
    name: str
    check_type: CheckType
    matched_by: Literal["same_host", "scan"] = Field(
        description="`same_host`: both name the same address or name. `scan`: the "
        "agent's last network scan found the one's address under the other's name"
    )
    needs_admin: bool = Field(description="Only an admin gives this check a parent")


class SuggestedParent(BaseModel):
    """A ping check, and the checks to have depend on it."""

    parent_id: UUID
    parent_name: str
    agent_id: UUID
    host: str
    add: list[SuggestedDependent]
    dependent_ids: list[UUID] = Field(
        description="The whole set to send to `/checks/{parent_id}/dependents`: those it "
        "has and those to add"
    )


class ParentElsewhere(BaseModel):
    """A check whose parent pings another host than the check is on."""

    check_id: UUID
    name: str
    host: str
    parent_id: UUID
    parent_name: str
    parent_host: str
    own_ping_id: UUID | None = Field(
        description="The ping check of the check's own host, if there is one"
    )
    own_ping_name: str | None


class RefusedLink(BaseModel):
    """A check on its ping check's machine that cannot depend on it."""

    check_id: UUID
    name: str
    reason: str


class ParentSuggestions(BaseModel):
    """Suggested parents, and the dependents that no longer fit theirs. Nothing is
    changed: `PUT /checks/{parent_id}/dependents` applies a suggestion."""

    suggestions: list[SuggestedParent]
    not_possible: list[RefusedLink]
    parent_elsewhere: list[ParentElsewhere] = Field(
        description="Dependents whose parent pings another address than theirs"
    )
    parent_unsure: list[ParentElsewhere] = Field(
        description="The same, where one is a name: the two may be one machine"
    )
    not_listed: int = Field(description="Checks left out of the lists above")
    compared: str = Field(description="What was compared, and what cannot be known")
