"""The startup of the application makes the Google sign-in of a host profile work.

The other tests of this sign-in put a stand-in in the place of the manager. Here the
settings are read from the environment and the real lifespan runs, so what it builds
is what answers. Google is not asked: the exchange runs on a stand-in of the flow.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials

import auth.roles
import auth.session
import db.qdrant as qdrant_db
import tasks.dense_vector_config as dense_vector_config
import tasks.geo_backfill as geo_backfill
from api import main
from api.routes import auth as auth_routes
from auth.oauth2 import OAuth2Manager
from config.settings import Settings
from tests.config._host_profile_switch import serve_profiles

HERE = "https://second.example.org"
DEFAULT = "https://app.example.com"
LOGIN = "/api/v1/auth/google/login"
CALLBACK = "/api/v1/auth/google/callback"
ENTRY = {"id": "second", "hosts": ["second.example.org"], "base_url": HERE, "enabled": True}
CLIENT = {"host_profile": "second", "client_id": "own-id", "client_secret": "own-secret"}


@pytest.fixture
def exchanged(monkeypatch, tmp_path) -> Iterator[list[dict[str, Any]]]:
    """The environment of a process without a default client; what each exchange was made with."""
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    async def _noop() -> None:
        return None

    monkeypatch.setattr(geo_backfill, "run_location_payload_backfill", _noop)
    monkeypatch.setattr(dense_vector_config, "run_dense_vector_config_reconcile", _noop)
    monkeypatch.setattr(qdrant_db, "ensure_payload_indexes_on_all", _noop)
    # The startup writes these; they come back after the test.
    for module, name in (
        (auth_routes, "_oauth2_manager"),
        (auth_routes, "_profile_oauth2_manager"),
        (auth_routes, "_session_manager"),
        (auth.session, "_active_session_manager"),
        (auth.roles, "_role_manager"),
        (main, "_session_middleware_manager"),
    ):
        monkeypatch.setattr(module, name, getattr(module, name))

    made: list[dict[str, Any]] = []

    def flow(config: dict[str, Any], *, scopes: Any, redirect_uri: str) -> Any:
        made.append({**config["web"], "redirect_uri": redirect_uri})
        return SimpleNamespace(fetch_token=MagicMock(), credentials=Credentials(token="t"))

    monkeypatch.setattr("auth.oauth2.Flow.from_client_config", flow)
    monkeypatch.setattr(
        OAuth2Manager,
        "get_user_info_web",
        lambda _self, _credentials: {
            "sub": "g-of-nobody",
            "email": "nobody@example.test",
            "email_verified": True,
        },
    )
    yield made


def _serve(monkeypatch, *clients: dict[str, str], enabled: bool = True) -> None:
    served = serve_profiles(monkeypatch, {**ENTRY, "enabled": enabled})
    with monkeypatch.context() as env:
        env.setenv("HOST_PROFILES", json.dumps([{**ENTRY, "enabled": False}]))
        env.setenv("HOST_PROFILE_GOOGLE_CLIENTS", json.dumps(list(clients)))
        read = Settings(_env_file=None).host_profile_google_clients
    monkeypatch.setattr(served, "host_profile_google_clients", read)
    # The custom-domain guard would answer the hosts of this test itself.
    monkeypatch.setattr(served, "mcp_public_domains_enabled", False)


def _offered(browser: TestClient) -> bool:
    return browser.get("/api/v1/auth/config").json()["google_oauth_enabled"]


def _browser(base_url: str) -> TestClient:
    return TestClient(
        main.app, base_url=base_url, follow_redirects=False, raise_server_exceptions=False
    )


def test_a_client_of_a_profile_is_enough(monkeypatch, exchanged) -> None:
    """A deployment whose default host has no Google client."""
    _serve(monkeypatch, CLIENT)
    with _browser(HERE) as browser:
        assert _offered(browser)
        start = browser.get(LOGIN, params={"return_to": "/"})
        assert start.status_code == 303, start.text
        asked = parse_qs(urlsplit(start.headers["location"]).query)
        assert asked["client_id"] == ["own-id"]
        assert asked["redirect_uri"] == [f"{HERE}{CALLBACK}"]

        end = browser.get(CALLBACK, params={"state": asked["state"][0], "code": "c"})
        # Google was asked and the identity was judged: the profile admits no new account.
        assert end.headers["location"].startswith(f"{HERE}/login?error=profile_not_allowed")
        assert [(m["client_id"], m["client_secret"], m["redirect_uri"]) for m in exchanged] == [
            ("own-id", "own-secret", f"{HERE}{CALLBACK}")
        ]


@pytest.mark.parametrize("clients", [(), (CLIENT,)])
def test_the_default_host_answers_as_before(monkeypatch, exchanged, clients) -> None:
    """Without ``GOOGLE_CLIENT_ID`` a client of a profile changes nothing there."""
    _serve(monkeypatch, *clients)
    with _browser(DEFAULT) as browser:
        assert not _offered(browser)
        for query in ({}, {"return_to": "/"}):
            start = browser.get(LOGIN, params=query)
            assert start.status_code == 500
            assert "OAuth2 manager not initialized" in start.text
            assert "set-cookie" not in start.headers
        end = browser.get(CALLBACK, params={"state": "s", "code": "c"})
        assert end.status_code == 303
        assert end.headers["location"].endswith("/login?error=oauth_failed&provider=google")
        # The starts of a signed-in session and the GitHub callback read this one.
        assert auth_routes._oauth2_manager is None
    assert exchanged == []


@pytest.mark.parametrize(("clients", "enabled"), [((), True), ((CLIENT,), False)])
def test_nothing_is_built_without_an_offered_sign_in(
    monkeypatch, exchanged, clients, enabled
) -> None:
    _serve(monkeypatch, *clients, enabled=enabled)
    with _browser(HERE):
        assert (auth_routes._oauth2_manager, auth_routes._profile_oauth2_manager) == (None, None)


def test_one_manager_serves_both(monkeypatch, exchanged) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "default-id")
    _serve(monkeypatch, CLIENT)
    with _browser(HERE) as browser:
        assert auth_routes._oauth2_manager is not None
        assert auth_routes._profile_oauth2_manager is None
        start = browser.get(LOGIN, params={"return_to": "/"})
        asked = parse_qs(urlsplit(start.headers["location"]).query)
        assert asked["client_id"] == ["own-id"]
