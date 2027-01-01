"""Where a completed sign-in sends the browser on the default profile (#3400).

Written before the redirect target depended on the host profile. Each row is a
``return_to`` and the answer recorded for it; the caller names no profile, as
every caller did. The answers are the same with no host profile configured and
with one listed that is not enabled. The path of an absolute target starts with one
slash, like a target without an origin.
"""

from __future__ import annotations

import pytest

from api.routes import auth as auth_routes
from config.host_profiles import HostProfile
from tests.auth._host_profiles import LISTED, use_profiles

STATES: dict[str, tuple[HostProfile, ...]] = {"empty": (), "listed": (LISTED,)}
DASHBOARD = "https://app.example.org/workspace/dashboard"

TARGETS: list[tuple[str | None, str]] = [
    (None, DASHBOARD),
    ("", DASHBOARD),
    ("/workspace/contexts", "/workspace/contexts"),
    ("/notes?tab=1#top", "/notes?tab=1#top"),
    ("notes", DASHBOARD),
    ("https://app.example.org/workspace/contexts", "https://app.example.org/workspace/contexts"),
    (
        "https://api.example.org/api/v1/oauth/authorize?client_id=c",
        "https://api.example.org/api/v1/oauth/authorize?client_id=c",
    ),
    ("http://localhost:3000/x", "http://localhost:3000/x"),
    ("http://localhost:8080/x", "http://localhost:8080/x"),
    ("https://app.example.org//x", DASHBOARD),
    ("https://app.example.org/x//y", "https://app.example.org/x//y"),
    ("http://localhost:8080//other.example/x", DASHBOARD),
    ("http://localhost:3000//x", DASHBOARD),
    ("https://other.example/x", DASHBOARD),
    ("//other.example/x", DASHBOARD),
    ("https://listed.example.org/x", DASHBOARD),
    ("https://second.example.org/x", DASHBOARD),
    ("javascript:alert(1)", DASHBOARD),
    ("JAVASCRIPT:alert(1)", DASHBOARD),
    ("data:text/html,x", DASHBOARD),
    ("/\\other.example", DASHBOARD),
    (" /notes", DASHBOARD),
    ("/notes ", DASHBOARD),
    ("/no\ttes", DASHBOARD),
]


@pytest.fixture(autouse=True)
def _urls(monkeypatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.org")
    monkeypatch.setenv("API_URL", "https://api.example.org")


@pytest.mark.parametrize("state", list(STATES))
@pytest.mark.parametrize(("return_to", "target"), TARGETS)
def test_the_redirect_targets(monkeypatch, state: str, return_to: str | None, target: str) -> None:
    use_profiles(monkeypatch, *STATES[state])
    assert auth_routes._safe_redirect_url(return_to) == target
