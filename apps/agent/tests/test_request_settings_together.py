"""An http or json check's request settings beside what else the check is told to do:
a target written with the dot a full name may end in, the certificate it reports, the
answer it keeps and what it says of a failed assertion."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from app.checks._secrets import given_secrets, without_secrets
from app.checks.http import HTTPCheck
from app.checks.json import JSONCheck
from test_request_settings import VALUE, _certificate, _check, _secret, sites

pytestmark = pytest.mark.unit

__all__ = ["sites"]


async def test_a_dotted_name_dialled_elsewhere_is_asked_for_without_its_dot(
    sites: Callable[..., Any], tmp_path: Path
) -> None:
    names: list[str | None] = []
    context = _certificate(tmp_path, "origin.example.test", days=40)
    context.sni_callback = lambda _sock, name, _ctx: names.append(name)
    site = await sites(lambda asked: asked, tls=context)
    dialled = f"127.0.0.1:{site.port}"

    result = await _check(
        HTTPCheck,
        "https://origin.example.test./",
        connect_to=dialled,
        verify_ssl=False,
        headers={"X-Token": "{{secret:s}}"},
        # The one name, however its dot is written.
        secrets=_secret(
            "https://origin.example.test",
            f"https://{dialled}",
            allow_unverified_tls=True,
        ),
    ).run()

    assert result["success"], result
    assert names == ["origin.example.test"]
    assert f"X-Token: {VALUE}\r\n" in site.asked[0]
    details = result["metrics"]["response"]["ssl_certificate"]
    assert details["subject"] == "origin.example.test"
    assert details["expiration_date"].endswith("GMT")


@pytest.mark.parametrize("sent_as", ["{{secret:s}}", "Bearer {{secret:s}}"])
async def test_what_a_failed_check_keeps_and_says_holds_no_secret(
    sites: Callable[..., Any], sent_as: str
) -> None:
    def echo(asked: str) -> str:
        token = asked.partition("X-Token: ")[2].partition("\r\n")[0]
        return json.dumps({"you": token, "title": f"<title>{token}</title>"})

    site = await sites(echo)
    origin = f"http://127.0.0.1:{site.port}"
    shared = {
        "headers": {"X-Token": sent_as},
        "secrets": _secret(origin),
        "keep_failed_answer": True,
    }
    asked_of = [
        (JSONCheck, [{"query": "you", "op": "eq", "value": "else"}]),
        (JSONCheck, [{"query": "you", "op": "matches", "value": "^tok/"}]),
        (JSONCheck, [{"query": "you", "op": "lt", "value": "5"}]),
        (HTTPCheck, [{"on": "body", "op": "contains", "value": "absent"}]),
    ]
    for kind, assertions in asked_of:
        check = _check(kind, origin, assertions=assertions, **shared)
        ran = await check.run()
        result = without_secrets(ran, given_secrets(check.config).mask)

        assert not result["success"], result
        assert "***" in result["response_data"]
        assert VALUE not in json.dumps(result), result
    assert all(VALUE in asked for asked in site.asked)
