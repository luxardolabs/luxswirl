"""A scan's coverage and the suggested parents, each read through an index, against the
plain comparison of every check with every host, on random ones."""

from __future__ import annotations

import ipaddress
import random
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.check_reach import one_host, reach_of
from app.core.datetime_utils import utc_now
from app.models.enum_model import JobStatus, JobType, UserRole
from app.schemas.job_schema import JobResponse
from app.services.core.parent_suggestion_core_service import (
    ParentSuggestionCoreService,
)
from app.services.core.scan_coverage_core_service import ScanCoverageCoreService

pytestmark = pytest.mark.unit


def _scan(agent: UUID, hosts: list[dict[str, Any]]) -> JobResponse:
    """A completed scan of the agent's that found `hosts`."""
    now = utc_now()
    return JobResponse(
        id=uuid4(),
        job_type=JobType.NETWORK_SCAN,
        agent_id=agent,
        params={},
        status=JobStatus.COMPLETED,
        created_at=now,
        updated_at=now,
        result={"discovered_hosts": hosts},
    )


def test_a_coverage_agrees() -> None:
    rng = random.Random(7)
    names = ["nas", "nas.lan", "nas.lan.example", "db", "db.lan", "NAS.lan", "x.nas"]
    ips = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "8.8.8.8", "fd00::1", "2001:4860::8"]
    ports = [22, 80, 443, 5432, 8006]
    counted_total = near_total = 0
    for _ in range(1500):
        agent = uuid4()
        checks: list[Any] = []
        for n in range(rng.randint(0, 7)):
            where = rng.choice(names + ips)
            port = rng.choice(ports)
            url_host = f"[{where}]" if ":" in where else where
            kind, target = rng.choice(
                [
                    ("ping", where),
                    ("tcp", f"{url_host}:{port}"),
                    ("http", f"https://{url_host}:{port}/a"),
                    ("http", f"http://{url_host}/"),
                    ("json", f"HTTPS://{url_host.upper()}/x"),
                    ("postgres", f"postgresql://u:p@{url_host}/d"),
                ]
            )
            checks.append(
                SimpleNamespace(
                    id=uuid4(),
                    display_name=f"c{n}",
                    agent_id=agent,
                    check_type=kind,
                    target=target,
                    connect_to=None,
                    nameserver=None,
                    connection_string=None,
                    port=None,
                    enabled=rng.random() > 0.2,
                )
            )
        here = {c.id for c in checks if rng.random() > 0.3}
        hosts = [
            {
                "ip": ip,
                "hostname": rng.choice([None, *names]),
                "open_ports": rng.sample(ports, rng.randint(0, 4)),
            }
            for ip in rng.sample(ips, rng.randint(1, 5))
        ]
        coverage = ScanCoverageCoreService.covered(
            _scan(agent, hosts), UserRole.EDITOR, checks, here, len(hosts)
        )
        gaps = {each.ip: each for each in coverage.hosts}
        unwatched = 0
        given: dict[str, int] = {}
        for h in hosts:
            if h["hostname"]:
                key = h["hostname"].lower()
                given[key] = given.get(key, 0) + 1
        for host in hosts:
            name = one_host(host["hostname"])
            public = host["ip"] in ("8.8.8.8", "2001:4860::8")
            own = name is not None and given[name] == 1 and not public
            known = {host["ip"], name} if own else {host["ip"]}
            reach = {c.id: reach_of(c) for c in checks}
            hit = [
                c
                for c in checks
                if c.enabled and c.id in here and reach[c.id].host in known
            ]
            counted_total += len(hit)
            unwatched += not hit
            ports_hit = {reach[c.id].port for c in hit}
            seen = sorted(p for p in host["open_ports"] if p in ports_hit)
            gap = gaps.pop(host["ip"], None)
            # A host is left out only when a check reaches it and each of its ports.
            assert (gap is None) == (bool(hit) and len(seen) == len(host["open_ports"]))
            if gap is None:
                continue
            assert gap.watched == bool(hit)
            assert gap.has_ping_check == any(c.check_type == "ping" for c in hit)
            assert gap.watched_ports == seen
            assert {p.port for p in gap.unwatched_ports} == {*host["open_ports"]} - {
                *seen
            }
            for port in gap.unwatched_ports:
                plain = set()
                for c in checks:
                    r = reach[c.id]
                    if r.port != port.port:
                        continue
                    counts = c.enabled and c.id in here
                    like = name is not None and (
                        r.host.startswith(name + ".")
                        or name.startswith(r.host + ".")
                        or (r.host == name and not own)
                    )
                    if (r.host in known and not counts) or like:
                        plain.add(c.id)
                near_total += len(plain)
                assert {n.check_id for n in port.near} == plain
        assert gaps == {}
        assert coverage.hosts_unwatched == unwatched
    assert counted_total > 500 and near_total > 300


NAMES = ["nas", "nas.lan", "nas.lan.example", "db.lan", "NAS.lan", "web.lan"]
IPS = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "8.8.8.8", "fd00::1", "2001:4860::8"]


def _random_check(rng: random.Random, agent: UUID, number: int) -> Any:
    where = rng.choice(NAMES + IPS)
    host = f"[{where}]" if ":" in where else where
    kind, target = rng.choice(
        [
            ("ping", where),
            ("ping", where.upper()),
            ("tcp", f"{host}:22"),
            ("http", f"https://{host}/a"),
            ("postgres", f"postgresql://u:p@{host}/d"),
        ]
    )
    return SimpleNamespace(
        id=uuid4(),
        display_name=f"c{number}",
        agent_id=agent,
        check_type=kind,
        target=target,
        connect_to=rng.choice([None, None, f"{host}:8443"]) if kind == "http" else None,
        nameserver=None,
        connection_string=None,
        port=None,
        enabled=rng.random() > 0.2,
        assignment_mode=rng.choice(["manual", "manual", None, "replicate"]),
        depends_on_check_id=None,
    )


def _plain_machine(hosts: list[dict[str, Any]], host: str) -> str:
    """The one private address the scan found under the name `host`, else `host`."""
    found = {h["ip"] for h in hosts if (h["hostname"] or "").lower() == host}
    if len(found) == 1 and not ipaddress.ip_address(only := found.pop()).is_global:
        return str(only)
    return host


def test_suggested_parents_agree() -> None:
    rng = random.Random(11)
    linked = moved = 0
    for _ in range(1500):
        agents = [uuid4(), uuid4()]
        checks = [
            _random_check(rng, rng.choice(agents), n) for n in range(rng.randint(8, 24))
        ]
        pings = [c for c in checks if c.check_type == "ping"]
        for check in checks:
            # One level, so no suggestion could make a loop.
            if check.check_type != "ping" and pings and rng.random() < 0.3:
                check.depends_on_check_id = rng.choice(pings).id
        scans = {
            agent: [
                {"ip": ip, "hostname": rng.choice([None, *NAMES]), "open_ports": []}
                for ip in rng.sample(IPS, rng.randint(0, 5))
            ]
            for agent in agents
        }
        results: Mapping[UUID, Mapping[str, Any]] = {
            agent: {"discovered_hosts": hosts} for agent, hosts in scans.items()
        }
        asked = rng.choice([None, agents[0]])
        told = ParentSuggestionCoreService.suggested(checks, results, asked)

        host = {c.id: reach.host for c in checks if (reach := reach_of(c))}
        machine = {c.id: _plain_machine(scans[c.agent_id], host[c.id]) for c in checks}
        own = [
            c
            for c in checks
            if c.assignment_mode in (None, "manual") and asked in (None, c.agent_id)
        ]
        wanted: dict[UUID, set[UUID]] = {}
        elsewhere = set()
        for check in own:
            if check.check_type == "ping":
                continue
            if check.depends_on_check_id:
                if machine[check.id] != machine[check.depends_on_check_id]:
                    elsewhere.add((check.id, check.depends_on_check_id))
                continue
            near = [
                p
                for p in own
                if p.check_type == "ping"
                and p.enabled
                and p.agent_id == check.agent_id
                and machine[p.id] == machine[check.id]
            ]
            if check.enabled and near:
                # One that names the very host before one the scan says is it.
                best = min(
                    near, key=lambda p: (host[p.id] != host[check.id], p.display_name)
                )
                wanted.setdefault(best.id, set()).add(check.id)
        assert {
            s.parent_id: {added.check_id for added in s.add} for s in told.suggestions
        } == wanted
        for suggestion in told.suggestions:
            # The whole set the call takes: none it has is lost.
            kept = {
                c.id for c in checks if c.depends_on_check_id == suggestion.parent_id
            }
            assert set(suggestion.dependent_ids) == wanted[suggestion.parent_id] | kept
        assert {
            (each.check_id, each.parent_id)
            for each in [*told.parent_elsewhere, *told.parent_unsure]
        } == elsewhere
        assert told.not_possible == []
        linked += sum(map(len, wanted.values()))
        moved += len(elsewhere)
    assert linked > 500
    assert moved > 300
