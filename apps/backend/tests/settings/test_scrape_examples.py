"""The Prometheus config the settings pages show scrapes LuxSwirl's TLS front.

Every front an install starts answers HTTPS, and Prometheus scrapes plain HTTP unless the job
says `scheme: https`, so an example without it is a copied config that never works.
"""

from __future__ import annotations

import re
from collections import defaultdict
from html import unescape
from types import SimpleNamespace

import pytest
from app.web.templates import templates

pytestmark = pytest.mark.unit


def _examples(name: str, **context: object) -> list[str]:
    html = templates.env.get_template(f"partials/settings/{name}").render(**context)
    blocks = re.findall(r"<code>(.*?)</code>", html, flags=re.DOTALL)
    return [unescape(b) for b in blocks if "scrape_configs:" in b]


@pytest.mark.parametrize("auth", [True, False])
def test_the_metrics_card_shows_a_config_that_speaks_https(auth: bool) -> None:
    (example,) = _examples(
        "metrics_card.html",
        metrics_settings=SimpleNamespace(
            enabled=True, auth_required=auth, bearer_token="t" if auth else None
        ),
        metrics_urls=defaultdict(str),
    )
    assert "\n    scheme: https\n" in example
    assert ("bearer_token_file:" in example) is auth


def test_a_new_token_is_shown_with_a_config_that_speaks_https() -> None:
    (example,) = _examples("metrics_token.html", generated=True, token="t")
    assert "\n    scheme: https\n" in example
    assert "bearer_token_file:" in example
