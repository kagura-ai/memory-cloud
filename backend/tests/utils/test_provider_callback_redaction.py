"""The query of a provider callback never reaches a log line.

It holds the authorization code and the state of a sign-in, and uvicorn's access
line prints the path with its query. ``_scrub_text`` is the chokepoint of every
log path (``test_tls_permission_redaction.py`` covers the pipelines).
"""

from __future__ import annotations

import pytest

from utils.logger import _scrub_text

QUERY = "state=a-state&code=4%2Fa-code&scope=openid+email&error_description=text"


@pytest.mark.parametrize("provider", ["google", "github"])
@pytest.mark.parametrize("slash", ["", "/"])
def test_the_whole_query_is_replaced(provider, slash) -> None:
    path = f"/api/v1/auth/{provider}/callback{slash}"
    line = f'198.51.100.7:40312 - "GET {path}?{QUERY} HTTP/1.1" 303'
    assert _scrub_text(line) == f'198.51.100.7:40312 - "GET {path}?[REDACTED] HTTP/1.1" 303'


@pytest.mark.parametrize(
    "text",
    [
        "GET /api/v1/auth/google/callback HTTP/1.1",
        "GET /api/v1/auth/google/login?locale=ja HTTP/1.1",
        "GET /api/v1/other/callback?x=1 HTTP/1.1",
    ],
)
def test_everything_else_is_untouched(text) -> None:
    assert _scrub_text(text) == text
