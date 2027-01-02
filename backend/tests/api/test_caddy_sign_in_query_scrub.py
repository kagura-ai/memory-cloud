"""The shipped proxy config keeps sign-in and authorize requests out of its logs.

The query of an OAuth authorize request holds the client's ``state`` and PKCE challenge,
``return_to`` repeats that whole address at the sign-in routes, and the callback of a
Google or GitHub sign-in receives the authorization code and the state. The API leaves
them out of its own log (``utils.logger``). Every copy of the rule of the proxy (access
log, Location, Refresh, default logger) must do the same and keep the rest of the line.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest

from tests.api.test_caddy_signup_link_scrub import _RULE, _TEMPLATE, _apply
from utils.logger import _scrub_text

AUTHORIZE = "/api/v1/oauth/authorize"
QUERY = "client_id=c&state=the-state&code_challenge=the-challenge&scope=memory%3Aread"
ASKED = quote(f"https://second.example.org{AUTHORIZE}?{QUERY}", safe="")
LOGIN = "https://second.example.org/login"


def _rules() -> list:
    rules = list(_RULE.finditer(_TEMPLATE.read_text(encoding="utf-8")))
    assert len(rules) == 4
    return rules


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        # The authorize request: its whole query, in whatever order it comes.
        (f"{AUTHORIZE}?{QUERY}", f"{AUTHORIZE}?REDACTED"),
        (f"{AUTHORIZE}/?{QUERY}", f"{AUTHORIZE}/?REDACTED"),
        (f"{AUTHORIZE}?token=x&invite=y&return_to=z&state=s", f"{AUTHORIZE}?REDACTED"),
        # The target, at the sign-in page (a Location too) and at the sign-in routes.
        (f"{LOGIN}?return_to={ASKED}", f"{LOGIN}?return_to=REDACTED"),
        (f"/api/v1/auth/login?return_to={ASKED}", "/api/v1/auth/login?return_to=REDACTED"),
        (
            f"/api/v1/auth/google/login?locale=en&return_to={ASKED}&accepted_terms=2026-09",
            "/api/v1/auth/google/login?locale=en&return_to=REDACTED&accepted_terms=2026-09",
        ),
        (
            f"{LOGIN}?profile_start_required=1&provider=google&return_to={ASKED}",
            f"{LOGIN}?profile_start_required=1&provider=google&return_to=REDACTED",
        ),
        # A target sent without encoding: the rest of its query is not the sign-in page's.
        (f"/login?return_to={AUTHORIZE}?{QUERY}", "/login?return_to=REDACTED"),
        (
            f"{LOGIN}?a=1&return_to=https://second.example.org{AUTHORIZE}/?{QUERY}#top",
            f"{LOGIN}?a=1&return_to=REDACTED#top",
        ),
        ("/login?return_to=/notes&next=keep", "/login?return_to=REDACTED&next=keep"),
        # The callback of a provider: its whole query.
        *(
            (
                f"/api/v1/auth/{provider}/callback?state=s&code=4%2F0abc&scope=email",
                f"/api/v1/auth/{provider}/callback?REDACTED",
            )
            for provider in ("google", "github")
        ),
        # The redirect back to an app carries the code this server issued.
        (
            "https://client.example.org/callback?code=the-code&iss=x",
            "https://client.example.org/callback?code=REDACTED&iss=x",
        ),
        (
            "https://client.example.org/cb?a=1&code=the-code",
            "https://client.example.org/cb?a=1&code=REDACTED",
        ),
        # Nothing else of a line is lost.
        (AUTHORIZE, AUTHORIZE),
        ("/api/v1/auth/google/callback", "/api/v1/auth/google/callback"),
        (
            f"{LOGIN}?error=oauth_expired&provider=google",
            f"{LOGIN}?error=oauth_expired&provider=google",
        ),
        ("/api/v1/oauth/token", "/api/v1/oauth/token"),
        (
            "/api/v1/memories?state=open&user_code=keep",
            "/api/v1/memories?state=open&user_code=keep",
        ),
    ],
)
def test_every_rule_keeps_the_request_out_of_the_line(original: str, expected: str) -> None:
    for rule in _rules():
        assert _apply(rule, original) == expected


@pytest.mark.parametrize(
    "address",
    [
        f"{AUTHORIZE}?{QUERY}",
        f"/api/v1/auth/login?return_to={ASKED}",
        f"/login?return_to={AUTHORIZE}?{QUERY}",
        "/api/v1/auth/google/callback?state=the-state&code=the-code",
        "/api/v1/auth/github/callback?code=the-code&state=the-state",
    ],
)
def test_the_proxy_and_the_api_leave_out_the_same_values(address: str) -> None:
    written = [_scrub_text(address), *(_apply(rule, address) for rule in _rules())]
    for line in written:
        assert "REDACTED" in line
        for secret in ("the-state", "the-challenge", "the-code"):
            assert secret not in line
