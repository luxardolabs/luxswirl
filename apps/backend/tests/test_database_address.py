"""DATABASE__URL is refused when its password is not percent-encoded and so reads
as part of the host, and the refusal quotes nothing of it: it is raised at import,
before the log redactor runs."""

from __future__ import annotations

import traceback

import pytest
from app.core.config import DatabaseSettings
from pydantic import ValidationError
from sqlalchemy import make_url

SCHEME = "postgresql+asyncpg"


@pytest.mark.parametrize(
    "address",
    [
        f"{SCHEME}://luxswirl:S3@cr3t:Tail77@db:5432/luxswirl",
        f"{SCHEME}://luxswirl:S3cr3t@Tail77@db:5432/luxswirl",
        f"{SCHEME}://luxswirl:S3cr3t@Tail77@db/luxswirl",
        f"{SCHEME}://luxswirl:S3@cr3t/Tail77@db:5432/luxswirl",
        f"{SCHEME}://luxswirl:S3cr3t@db:Tail77/luxswirl",
        "luxswirl:S3cr3t@Tail77",
        "",
    ],
)
def test_an_address_that_reads_wrong_is_refused_and_not_quoted(address: str) -> None:
    with pytest.raises(ValidationError) as refused:
        DatabaseSettings(url=address)

    said = "".join(traceback.format_exception(refused.value))
    assert "DATABASE__URL" in said
    assert "percent-encoded" in said
    for part in ("S3", "cr3t", "Tail77"):
        assert part not in said


@pytest.mark.parametrize(
    ("address", "password"),
    [
        (f"{SCHEME}://luxswirl:pw@db:5432/luxswirl", "pw"),
        (f"{SCHEME}://luxswirl:S3%40cr3t%3ATail77@db/luxswirl", "S3@cr3t:Tail77"),
        (f"{SCHEME}://luxswirl:S3cr3t/pa#ss?x@db:5432/luxswirl", "S3cr3t/pa#ss?x"),
        # A hosted PostgreSQL that names its server in the user.
        (f"{SCHEME}://luxswirl@server:pw@db:5432/luxswirl", "pw"),
        (f"{SCHEME}://luxswirl:pw@[::1]:5432/luxswirl?ssl=require", "pw"),
        (f"{SCHEME}:///luxswirl?host=/var/run/postgresql", None),
        (f"{SCHEME}://luxswirl:pw@db/odd@name", "pw"),
    ],
)
def test_an_address_that_reads_right_is_kept(
    address: str, password: str | None
) -> None:
    kept = DatabaseSettings(url=address).url

    assert kept == address
    assert make_url(kept).password == password
