"""Which address of the MCP endpoint a host profile serves (#3420).

An additional profile serves ``/mcp`` on the host of its issuer. Every other
path of the endpoint, and every path on another host of the profile, answers
like a path that does not exist: before the ``Origin`` check, a credential, a
database session and a Redis command. ``SPLIT`` has its issuer on
``www.second.example.org``. ``/mcp/w/{workspace_id}`` alone is in
``test_mcp_profile_workspace_route.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import api.main as main
from auth.profile_surfaces import require_default_profile, require_mcp_surface
from config.settings import get_settings
from mcp_server.public import transport as public_transport
from tests.api._profile_requests import SECOND_HOST
from tests.api._route_inventory import route_dependency_calls
from tests.api.test_mcp_profile_workspace_route import METHODS
from tests.auth._host_profiles import SECOND, recording_store, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT
from tests.integration._oauth_profile_pins import AsyncRedisRecorder
from tests.mcp_server.test_mcp_host_profile_pins import INITIALIZE

ISSUER_HOST = b"www.second.example.org"
ENDPOINT = ["/mcp", "/mcp/"]
PUBLIC_PATH = f"/mcp/public/pmcp_{'A' * 22}"
OTHERS = [
    PUBLIC_PATH,
    f"{PUBLIC_PATH}/",
    "/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
    "/mcp/sse",
    "/mcp/messages/",
    "/mcp/anything",
    "/mcp//",
    "/mcpanything",
]
HEADERS = [
    pytest.param({}, id="plain"),
    pytest.param({"Origin": "https://other.example"}, id="foreign-origin"),
    pytest.param({"Authorization": "Bearer opaque-token"}, id="token"),
    pytest.param({"Authorization": "Bearer kagura_some-key"}, id="key"),
]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The whole application; what a request reads, and what reaches an endpoint, is recorded."""
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", "https://memory.example.com")
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)
    monkeypatch.setattr(settings, "mcp_public_endpoints_enabled", True)
    state = SimpleNamespace(opened=[], public=AsyncMock(return_value=(None, False)))

    def no_session() -> Any:
        state.opened.append("session")
        raise AssertionError("no database session expected")

    monkeypatch.setattr("db.base._get_session_factory", no_session)
    monkeypatch.setattr(public_transport, "_load", state.public)
    _, store = recording_store(monkeypatch, 3600)
    redis = AsyncRedisRecorder()
    monkeypatch.setattr("db.redis.get_redis_client", lambda: redis)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    use_profiles(monkeypatch, SPLIT)

    def send(host: bytes, method: str, path: str, **kwargs: Any) -> Any:
        # No lifespan: a client that is not entered starts none.
        client = TestClient(main.app, base_url=f"http://{host.decode()}")
        return client.request(method, path, follow_redirects=False, **kwargs)

    state.send = send
    state.touched = lambda: [*state.opened, *store.commands, *redis.commands]
    return state


def _is_an_unknown_path(
    served: SimpleNamespace, host: bytes, method: str, path: str, headers: dict[str, str]
) -> None:
    unknown = served.send(host, method, "/no-such-path", headers=headers)
    before = served.touched()
    answer = served.send(host, method, path, headers=headers)
    assert unknown.status_code == 404
    assert (answer.status_code, answer.content) == (404, unknown.content), path
    assert dict(answer.headers) == dict(unknown.headers), path
    assert served.touched() == before
    served.public.assert_not_awaited()


@pytest.mark.parametrize("headers", HEADERS)
@pytest.mark.parametrize("method", METHODS)
def test_another_host_of_the_profile_serves_nothing(
    served: SimpleNamespace, method: str, headers: dict[str, str]
) -> None:
    for path in ENDPOINT:
        _is_an_unknown_path(served, SECOND_HOST, method, path, headers)


@pytest.mark.parametrize("headers", HEADERS)
@pytest.mark.parametrize("host", [SECOND_HOST, ISSUER_HOST], ids=["base-url", "issuer"])
@pytest.mark.parametrize("method", METHODS)
def test_the_other_paths_of_the_endpoint_are_closed(
    served: SimpleNamespace, method: str, host: bytes, headers: dict[str, str]
) -> None:
    for path in OTHERS:
        _is_an_unknown_path(served, host, method, path, headers)


@pytest.mark.parametrize("host", [ISSUER_HOST, ISSUER_HOST + b":8443"], ids=["plain", "port"])
@pytest.mark.parametrize("path", ENDPOINT)
def test_the_endpoint_is_reached_on_the_issuer_host(
    served: SimpleNamespace, path: str, host: bytes
) -> None:
    plain = served.send(host, "POST", path, json=INITIALIZE)
    assert plain.status_code == 401
    assert plain.json()["error"] == "invalid_request"
    foreign = {"Origin": "https://other.example"}
    refused = served.send(host, "POST", path, json=INITIALIZE, headers=foreign)
    assert refused.status_code == 403
    assert "www-authenticate" not in refused.headers
    assert served.touched() == []


def test_one_host_for_everything(served: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    for path in ENDPOINT:
        assert served.send(SECOND_HOST, "POST", path, json=INITIALIZE).status_code == 401
        _is_an_unknown_path(served, ISSUER_HOST, "POST", path, {})


def test_the_default_host_reaches_every_path(served: SimpleNamespace) -> None:
    """The answers themselves are in ``test_mcp_profile_default_pins.py``."""
    host = b"memory.example.com"
    unknown = served.send(host, "POST", "/no-such-path")
    for path in [*ENDPOINT, *OTHERS]:
        answer = served.send(host, "POST", path, json=INITIALIZE)
        assert (answer.status_code, answer.content) != (404, unknown.content), path
    assert served.public.await_count == 2


def test_each_route_has_one_check() -> None:
    checks = {require_default_profile, require_mcp_surface}
    found = {
        route.path: [call for call in route_dependency_calls(route, ()) if call in checks]
        for route in main.app.router.routes
        if getattr(route, "path", "").startswith("/mcp")
    }
    assert found == {
        "/mcp/w/{workspace_id}{path:path}": [require_default_profile],
        "/mcp/public/{public_id}{path:path}": [require_default_profile],
        "/mcp{path:path}": [require_mcp_surface],
    }
