"""An agent's job result is read by what its type should hold: any other value is
as if it were not sent, so the result ends its job and its panel opens."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.enum_model import JobStatus, JobType
from app.models.job_model import Job
from app.schemas.job_schema import JobResultSubmit
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.job_core_service import JobCoreService
from app.services.core.network_scan_core_service import NetworkScanCoreService
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

SCAN, DISCOVER = JobType.NETWORK_SCAN, JobType.NETWORK_DISCOVER
HOST = {"ip": "192.168.7.10", "hostname": None, "open_ports": [80]}
CHUNK = {
    "subnet": "10.0.0.0/25",
    "duration_seconds": 1,
    "hosts_scanned": 1,
    "hosts_found": 1,
}
IFACE = {"name": "eth0", "ip": "10.0.0.2", "cidr": "10.0.0.0/24"}
HUGE = 10**400

ODD: dict[str, tuple[JobType, dict[str, Any]]] = {
    "a plain scan": (SCAN, {"chunk_metrics": [CHUNK, CHUNK]}),
    "chunks text": (SCAN, {"chunk_metrics": "xy"}),
    "chunks number": (SCAN, {"chunk_metrics": 5}),
    "chunks of nulls": (SCAN, {"chunk_metrics": [None]}),
    "chunks empty": (SCAN, {"chunk_metrics": [{}, {}]}),
    "a chunk's huge figure": (
        SCAN,
        {"chunk_metrics": [{**CHUNK, "duration_seconds": HUGE}, CHUNK]},
    ),
    "a huge count": (SCAN, {"hosts_responding": HUGE, "hosts_scanned": 1}),
    "a huge duration": (SCAN, {"scan_duration_seconds": HUGE}),
    "interfaces on a scan": (SCAN, {"interfaces": [5]}),
    "params text": (SCAN, {"scan_params": "x"}),
    "a plain discovery": (DISCOVER, {"interfaces": [IFACE]}),
    "interfaces mapping": (DISCOVER, {"interfaces": {"a": 1}}),
    "interfaces number": (DISCOVER, {"interfaces": 5}),
    "interfaces of nulls": (
        DISCOVER,
        {"interfaces": [None], "default_gateway": "10.0.0.1"},
    ),
    "interfaces of text": (
        DISCOVER,
        {"interfaces": ["eth0"], "real_gateway": "10.0.0.1"},
    ),
    "an interface with no cidr": (DISCOVER, {"interfaces": [{"name": "eth0"}]}),
    "an interface of lists": (
        DISCOVER,
        {"interfaces": [{"name": [], "cidr": {}, "suggested_scan": [1]}]},
    ),
    "neighbors number": (DISCOVER, {"arp_neighbors": 5}),
    "recommendations number": (DISCOVER, {"recommendations": 5}),
    "gateways of lists": (
        DISCOVER,
        {"interfaces": [IFACE], "default_gateway": [1], "real_gateway": {"a": 1}},
    ),
}


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url=f"https://{settings.allowed_hosts[0]}",
        cookies={settings.security.session_cookie_name: token},
    ) as c:
        yield c
    limiter.reset()


async def _job(db: AsyncSession, job_type: JobType, **fields: Any) -> Job:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        job_type=job_type,
        agent_id=agent.id,
        params={},
        **{"status": JobStatus.RUNNING, **fields},
    )
    db.add(job)
    await db.flush()
    return job


def _whole(job_type: JobType, result: dict[str, Any]) -> dict[str, Any]:
    return {"discovered_hosts": [HOST], **result} if job_type == SCAN else result


@pytest.mark.integration
@pytest.mark.parametrize("case", ODD)
async def test_an_odd_result_ends_its_job_and_its_panel_opens(
    db: AsyncSession, client: AsyncClient, case: str
) -> None:
    job_type, result = ODD[case]
    job = await _job(db, job_type)

    done = await JobCoreService.submit_job_result(
        db,
        job.id,
        JobResultSubmit(status=JobStatus.COMPLETED, result=_whole(job_type, result)),
    )

    assert done is not None and done.status == JobStatus.COMPLETED
    panel = await client.get(f"/jobs/{job.id}/detail")
    assert panel.status_code == 200, panel.text[:200]
    assert (await client.get("/jobs")).status_code == 200


@pytest.mark.integration
@pytest.mark.parametrize("case", ODD)
async def test_a_result_stored_as_it_was_sent_is_still_read(
    db: AsyncSession, client: AsyncClient, case: str
) -> None:
    """Rows stored before results were read this way."""
    job_type, result = ODD[case]
    job = await _job(
        db, job_type, status=JobStatus.COMPLETED, result=_whole(job_type, result)
    )

    panel = await client.get(f"/jobs/{job.id}/detail")
    assert panel.status_code == 200, panel.text[:200]
    assert (await client.get("/jobs")).status_code == 200


@pytest.mark.unit
@pytest.mark.parametrize(
    ("ip", "read"),
    [
        ("10.1.2.3", "10.1.2.3"),
        ("fd00::1%eth0.100", "fd00::1%eth0.100"),
        ("::1%]@10.9.9.9#", None),
        ("fe80::1%]@10.9.9.9?a=", None),
        ("::1%<b>x</b>", None),
        ("::1%a\nb", None),
    ],
)
def test_a_scan_ips_zone_is_plain(ip: str, read: str | None) -> None:
    hosts = NetworkScanCoreService.scan_hosts(
        {"discovered_hosts": [{"ip": ip, "open_ports": [80]}]}
    )
    assert hosts[0]["ip"] == read


@pytest.mark.integration
async def test_a_host_with_no_address_offers_no_check(
    db: AsyncSession, client: AsyncClient
) -> None:
    job = await _job(
        db,
        SCAN,
        status=JobStatus.COMPLETED,
        result={"discovered_hosts": [{"ip": "nonsense", "open_ports": [80]}]},
    )

    panel = await client.get(f"/jobs/{job.id}/detail")

    assert panel.status_code == 200
    assert "ping_None" not in panel.text
    assert "http_None" not in panel.text
