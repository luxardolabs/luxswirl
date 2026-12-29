"""The scan panel's derived values must match what the template used to compute.

The template decided "is this host already fully monitored?" by rebuilding the
check names a scan would create — a 25-line block, written twice, with the port
lists inline. Those lists are shared with the creation path now, so a port added
for creation is also a port the panel counts.
"""

from __future__ import annotations

import re

from app.core.scan_check_names import web_url
from app.core.scan_panel import build_scan_view, quick_checks
from app.services.core.network_scan_core_service import NetworkScanCoreService


def _host(ip, hostname=None, ports=None):
    return {"ip": ip, "hostname": hostname, "open_ports": ports or []}


def test_no_result_returns_empty_shape():
    view = build_scan_view(None, set())
    assert view["scan_hosts"] == []
    assert view["scan_new_count"] == 0
    assert view["scan_monitored_count"] == 0
    assert view["scan_response_pct"] is None


def test_hosts_sort_by_ip():
    result = {"discovered_hosts": [_host("10.0.0.9"), _host("10.0.0.1")]}
    ips = [h["ip"] for h in build_scan_view(result, set())["scan_hosts"]]
    assert ips == ["10.0.0.1", "10.0.0.9"]


def test_a_host_is_monitored_only_when_every_check_exists():
    """Ping plus one per recognised port — miss one and the host is 'new'."""
    host = _host("10.0.0.5", ports=[22, 443])
    result = {"discovered_hosts": [host]}

    partial = {"ping_10_0_0_5", "ssh_10_0_0_5_22"}
    view = build_scan_view(result, partial)
    assert view["scan_hosts"][0]["all_checks_exist"] is False
    assert (view["scan_new_count"], view["scan_monitored_count"]) == (1, 0)

    complete = partial | {"http_10_0_0_5_443"}
    view = build_scan_view(
        {"discovered_hosts": [_host("10.0.0.5", ports=[22, 443])]}, complete
    )
    assert view["scan_hosts"][0]["all_checks_exist"] is True
    assert (view["scan_new_count"], view["scan_monitored_count"]) == (0, 1)


def test_hostname_wins_over_ip_in_the_check_name():
    host = _host("10.0.0.5", hostname="db01.example.com", ports=[5432])
    view = build_scan_view(
        {"discovered_hosts": [host]},
        {"ping_db01_example_com", "db_db01_example_com_5432"},
    )
    assert view["scan_hosts"][0]["all_checks_exist"] is True


def test_a_port_no_category_names_counts_as_a_tcp_check():
    result = {"discovered_hosts": [_host("10.0.0.5", ports=[9999])]}
    view = build_scan_view(result, {"ping_10_0_0_5"})
    assert view["scan_hosts"][0]["all_checks_exist"] is False

    view = build_scan_view(result, {"ping_10_0_0_5", "tcp_10_0_0_5_9999"})
    assert view["scan_hosts"][0]["all_checks_exist"] is True


def test_response_rate():
    view = build_scan_view({"hosts_responding": 3, "hosts_scanned": 8}, set())
    assert view["scan_response_pct"] == 37.5


def test_response_rate_is_none_when_nothing_was_scanned():
    assert (
        build_scan_view({"hosts_responding": 0, "hosts_scanned": 0}, set())[
            "scan_response_pct"
        ]
        is None
    )


def test_chunks_split_on_whether_they_found_anything():
    result = {
        "chunk_metrics": [
            {"hosts_found": 2, "hosts_scanned": 10},
            {"hosts_found": 0, "hosts_scanned": 10},
        ]
    }
    view = build_scan_view(result, set())
    assert len(view["scan_chunks_with_findings"]) == 1
    assert len(view["scan_chunks_without_findings"]) == 1
    assert view["scan_chunks_with_findings"][0]["found_pct"] == 20.0


def test_quick_checks_are_one_per_open_port_then_ping():
    """A host's quick-create buttons: in the scan's port order, ping last, each with
    the check values it posts."""
    host = _host("10.0.0.5", hostname="nas.lan", ports=[443, 9999, 22, 5432])

    buttons = build_scan_view({"discovered_hosts": [host]}, {"ssh_nas_lan_22"})[
        "scan_hosts"
    ][0]["quick_checks"]

    assert [(b["kind"], b["port"], b["exists"]) for b in buttons] == [
        ("web", 443, False),
        ("other", 9999, False),
        ("ssh", 22, True),
        ("database", 5432, False),
        ("ping", None, False),
    ]
    assert buttons[0]["vals"] == {
        "check_type": "http",
        "target": "https://nas.lan:443",
        "display_name": "http_nas_lan_443",
        "port": "443",
        "names": "http_nas_lan_443",
    }
    assert buttons[1]["vals"] == {
        "check_type": "tcp",
        "target": "nas.lan:9999",
        "display_name": "tcp_nas_lan_9999",
        "port": "9999",
        "names": "tcp_nas_lan_9999",
    }
    assert buttons[2]["vals"]["target"] == "nas.lan:22"
    assert buttons[3]["title"] == "Create TCP check for database port 5432"
    assert buttons[4]["vals"] == {
        "check_type": "ping",
        "target": "nas.lan",
        "display_name": "ping_nas_lan",
    }


def test_every_count_in_a_scan_result_agrees():
    """A host running both a web server and SSH is in both, in every listing."""
    result = {
        "discovered_hosts": [
            _host("10.0.0.1", ports=[22, 80]),
            _host("10.0.0.2", ports=[22, 8443, 9999]),
            _host("10.0.0.3", ports=[2222, 1433]),
            _host("10.0.0.4"),
        ],
        "scan_params": {"ports": [22, 80, 1433, 2222, 8443, 9999]},
    }

    enriched = NetworkScanCoreService.enrich_result(result)

    counts = {k: len(v) for k, v in enriched["categorized_hosts"].items()}
    assert counts == {"web": 2, "ssh": 3, "database": 1, "other": 1}
    assert enriched["host_categories"] == {
        "web_servers": 2,
        "ssh_servers": 3,
        "database_servers": 1,
        "other_services": 1,
        "no_open_ports": 1,
    }
    assert {k: len(v) for k, v in enriched["hosts_by_category"].items()} == {
        "web_servers": 2,
        "ssh_servers": 3,
        "database_servers": 1,
        "other_hosts": 1,
    }
    for summary in (enriched["summary"], enriched["port_aware_summary"]):
        assert [int(n) for n in re.findall(r"\d+", summary)] == [4, 2, 3, 1, 1]
    assert NetworkScanCoreService.category_counts(
        NetworkScanCoreService.scan_hosts(result)
    ) == {**counts, "no_open_ports": 1}


def test_a_web_ports_url_is_https_on_the_tls_ports_and_brackets_ipv6():
    assert web_url("nas.lan", 443) == "https://nas.lan:443"
    assert web_url("nas.lan", 8080) == "http://nas.lan:8080"
    assert web_url("fd00::5", 80) == "http://[fd00::5]:80"


def test_a_tcp_button_brackets_an_ipv6_address():
    (button, _) = quick_checks(_host("fd00::5", ports=[1883]), set())
    assert button["vals"]["target"] == "[fd00::5]:1883"
