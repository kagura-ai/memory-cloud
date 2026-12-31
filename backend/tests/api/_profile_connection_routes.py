"""The two connection routes on the shared application, for one test (#3414).

``api.main.app`` serves them only while ``HOST_PROFILES`` lists an entry, and the
tests import it with the setting empty.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from api.main import app
from api.routes.profile_oauth_connections import register_profile_oauth_connection_routes
from tests.api.test_host_profile_gate import PROFILES, _settings

CONNECTIONS = "/api/v1/me/oauth/connections"
ITEM = f"{CONNECTIONS}/{{grant_id}}"
CONNECTION_ROUTES = [("GET", CONNECTIONS), ("DELETE", ITEM)]


def serve_connection_routes(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """Register the routes as a non-empty setting does; undone with ``monkeypatch``.

    The route list of the application and its cached document are replaced. The
    resolver is not touched: a test names its profiles with ``use_profiles``.
    """
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    monkeypatch.setattr(app, "openapi_schema", None)
    # The settings are read from an environment of their own.
    with monkeypatch.context() as environment:
        settings = _settings(environment, PROFILES)
    assert register_profile_oauth_connection_routes(app, settings) is True
    return app
