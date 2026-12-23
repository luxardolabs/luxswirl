"""A discovery result's gateway the server cannot read is logged, and the rest is kept.

The agent writes `default_gateway`; a value that is no IP address cannot be
matched to an interface. The enrichment carries on without it and says so at
WARNING, a level production keeps.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from app.services.core.network_discover_core_service import NetworkDiscoverCoreService


def test_unreadable_default_gateway_is_logged_and_interfaces_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    interfaces = [{"name": "eth0", "cidr": "192.168.1.10/24"}]
    with caplog.at_level(logging.DEBUG):
        enriched = NetworkDiscoverCoreService.enrich_result(
            {"default_gateway": "not-an-ip", "interfaces": interfaces}
        )

    assert enriched["interfaces"] == [{"name": "eth0", "cidr": "192.168.1.10/24"}]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [
        "Could not match the default gateway to an interface; "
        "interfaces are left without a gateway"
    ]
    assert warnings[0].exc_info is not None


def test_readable_default_gateway_is_set_on_its_interface() -> None:
    enriched = NetworkDiscoverCoreService.enrich_result(
        {
            "default_gateway": "192.168.1.1",
            "interfaces": [{"name": "eth0", "cidr": "192.168.1.10/24"}],
        }
    )

    assert enriched["interfaces"][0]["gateway"] == "192.168.1.1"


def _suggested(enriched: dict[str, Any]) -> tuple[object, object]:
    return enriched["suggested_scan"], enriched["suggested_scan_guessed"]


def test_a_gateway_seen_from_inside_a_container_gives_a_guess() -> None:
    enriched = NetworkDiscoverCoreService.enrich_result(
        {
            "is_containerized": True,
            "docker_gateway": "172.17.0.1",
            "real_gateway": "10.0.64.1",
            "default_gateway": "10.0.64.1",
            "interfaces": [],
        }
    )

    assert _suggested(enriched) == ("10.0.64.0/24", True)
    assert enriched["inferred_network"] == "10.0.64.0/24"
    assert enriched["suggested_scan_note"].startswith("A guess:")
    assert "(a guess)" in enriched["warning"]


def test_a_gateway_on_one_of_the_agents_own_networks_uses_its_netmask() -> None:
    enriched = NetworkDiscoverCoreService.enrich_result(
        {
            "is_containerized": True,
            "docker_gateway": "172.17.0.1",
            "real_gateway": "10.0.64.1",
            "default_gateway": "10.0.64.1",
            "interfaces": [
                {
                    "name": "eth1",
                    "ip": "10.0.70.9",
                    "cidr": "10.0.64.0/18",
                    "suggested_scan": "10.0.64.0/18",
                }
            ],
        }
    )

    assert _suggested(enriched) == ("10.0.64.0/18", False)
    assert enriched["suggested_scan_note"] is None
    assert "guess" not in enriched["warning"]


@pytest.mark.parametrize(
    ("iface", "expected", "note"),
    [
        # an older agent cuts a /18 it can see down to the /24 it is in
        (
            {"name": "eth0", "ip": "10.0.70.9", "cidr": "10.0.64.0/18"},
            ("10.0.64.0/18", False),
            None,
        ),
        # and names the interface it assumed a /24 for `default`
        (
            {"name": "default", "ip": "10.0.70.9", "cidr": "10.0.70.0/24"},
            ("10.0.70.0/24", True),
            "A guess:",
        ),
        (
            {
                "name": "eth0",
                "ip": "10.0.70.9",
                "cidr": "10.0.70.0/24",
                "netmask_assumed": True,
            },
            ("10.0.70.0/24", True),
            "A guess:",
        ),
        (
            {"name": "eth0", "ip": "10.9.70.9", "cidr": "10.0.0.0/8"},
            ("10.9.70.0/24", False),
            "A part of the network:",
        ),
        # what the agent sent is kept when its cidr is not one
        (
            {"name": "eth0", "ip": "10.0.70.9", "cidr": "nonsense"},
            ("10.0.70.0/24", None),
            None,
        ),
    ],
)
def test_an_interfaces_suggestion_is_held_to_the_netmask_it_reports(
    iface: dict[str, Any], expected: tuple[str, bool | None], note: str | None
) -> None:
    enriched = NetworkDiscoverCoreService.enrich_result(
        {"interfaces": [{**iface, "suggested_scan": "10.0.70.0/24"}]}
    )

    assert _suggested(enriched) == expected
    assert enriched["inferred_network"] == expected[0]
    said = enriched["suggested_scan_note"]
    assert said is None if note is None else said.startswith(note)
