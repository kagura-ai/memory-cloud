"""``GET /auth/providers`` on a host profile (#3402).

A provider is listed only where its sign-in can start, as the two flags of
``GET /auth/config`` already say. An additional profile does not serve the route
(#3425); what the route itself answers there is asked of a small application.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import auth
from config.settings import get_settings
from tests.api._profile_requests import open_provider_surface
from tests.api.test_profile_session_route_pins import CASES, EXPECTED, PROVIDERS, run_case
from tests.api.test_session_mfa_gate import (
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import LISTED, SECOND, no_access_read, use_profiles
from tests.auth._mfa_policy import set_providers

APP = "app.example.com"
SECOND_NAME = "second.example.org"
BOTH = EXPECTED["providers, both"].body


@pytest.fixture
def client(monkeypatch, stack):  # noqa: F811
    client, _sessions = stack
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    set_providers(monkeypatch, "google", "github")
    monkeypatch.setenv("AUTH_PROVIDERS", "auto")
    use_profiles(monkeypatch, SECOND)
    return client


def _listed(client, host: str) -> dict:
    """The list, which agrees with the flags of the sign-in page on every host."""
    answer = client.get(PROVIDERS, headers={"host": host})
    assert answer.status_code == 200
    config = client.get("/api/v1/auth/config", headers={"host": host}).json()
    offered = {config["google_oauth_enabled"], config["github_oauth_enabled"]}
    assert offered == {answer.json()["providers"] != []}
    return answer.json()


@pytest.fixture
def router_alone(client) -> TestClient:
    """The sign-in routes without the middlewares of the application."""
    app = FastAPI()
    app.include_router(auth.router, prefix="/api/v1")
    return TestClient(app)


def test_an_additional_profile_does_not_serve_the_list(client):
    answer = client.get(PROVIDERS, headers={"host": SECOND_NAME})
    unknown = client.get("/no-such-path", headers={"host": SECOND_NAME})
    assert (answer.status_code, answer.content) == (404, unknown.content)


def test_an_additional_profile_lists_no_provider(router_alone):
    assert _listed(router_alone, SECOND_NAME) == {"providers": []}


def test_the_default_profile_lists_them_while_a_profile_is_enabled(client):
    assert len(BOTH["providers"]) == 2
    assert _listed(client, APP) == BOTH


def test_the_list_follows_the_surface(monkeypatch, router_alone):
    open_provider_surface(monkeypatch)
    assert _listed(router_alone, SECOND_NAME) == BOTH


@pytest.mark.parametrize("name", [name for name, case in CASES.items() if case.path == PROVIDERS])
def test_a_listed_profile_changes_nothing(monkeypatch, stack, name):  # noqa: F811
    client, _sessions = stack
    use_profiles(monkeypatch, LISTED)
    entered = no_access_read(monkeypatch)
    seen = run_case(monkeypatch, client, name)
    assert seen == EXPECTED[name]
    assert seen.commands == [] and entered == []
