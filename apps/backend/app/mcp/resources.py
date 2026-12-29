"""The resources a client can attach to a conversation: the fleet's health, one check
and one status page, each as the JSON document a tool answers.

A resource is that tool's answer under an address: the same handler, so the same
masking, and the same gate (`RESOURCE_TOOLS` in the registry). The lists name kinds of
document alone, never what is stored: a check or page is attached by its id.
"""

import re
from dataclasses import dataclass
from typing import Any

from mcp.types import Resource, ResourceTemplate
from pydantic import AnyUrl

from app.mcp.tools import HANDLERS, ToolHandler

_JSON = "application/json"

# Each kind of resource by its name in the registry.
RESOURCES: dict[str, Resource] = {
    "fleet_health": Resource(
        uri=AnyUrl("luxswirl://fleet-health"),
        name="fleet_health",
        title="Fleet health",
        description=(
            "What needs a look now: the checks down, flapping, slow or silent, and the "
            "agents offline or off the clock. As the fleet_health tool answers it."
        ),
        mimeType=_JSON,
    ),
}
TEMPLATES: dict[str, ResourceTemplate] = {
    "check": ResourceTemplate(
        uriTemplate="luxswirl://checks/{check_id}",
        name="check",
        title="A check",
        description=(
            "One check: its settings, its health now and its success rate over a day. "
            "As the get_check tool answers it."
        ),
        mimeType=_JSON,
    ),
    "status_page": ResourceTemplate(
        uriTemplate="luxswirl://status-pages/{status_page_id}",
        name="status_page",
        title="A status page",
        description=(
            "One status page: its settings, its items in order and the address a "
            "person opens. As the get_status_page tool answers it."
        ),
        mimeType=_JSON,
    ),
}
# What each kind's address looks like, its one variable named as the tool's argument.
_ADDRESSES: dict[str, re.Pattern[str]] = {
    "fleet_health": re.compile(r"luxswirl://fleet-health/?"),
    "check": re.compile(r"luxswirl://checks/(?P<check_id>[^/?#]+)"),
    "status_page": re.compile(r"luxswirl://status-pages/(?P<status_page_id>[^/?#]+)"),
}
_READERS: dict[str, ToolHandler] = {
    "fleet_health": HANDLERS["fleet_health"],
    "check": HANDLERS["get_check"],
    "status_page": HANDLERS["get_status_page"],
}
# The name an address of no resource is refused and audited under.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Reading:
    """One resource asked for: its name, and what its reader takes."""

    name: str
    arguments: dict[str, Any]

    @property
    def reader(self) -> ToolHandler:
        return _READERS[self.name]

    @property
    def schema(self) -> dict[str, Any]:
        """The arguments an address of this resource names, as a tool's input schema:
        the audit keeps no value it does not. An unknown address names none."""
        address = _ADDRESSES.get(self.name)
        names = address.groupindex if address else ()
        return {"properties": {name: {"type": "string"} for name in names}}


def reading(uri: str) -> Reading:
    """Which resource `uri` names; `UNKNOWN`, with the address, when it names none."""
    for name, address in _ADDRESSES.items():
        found = address.fullmatch(uri)
        if found:
            return Reading(name, dict(found.groupdict()))
    return Reading(UNKNOWN, {"uri": uri})
