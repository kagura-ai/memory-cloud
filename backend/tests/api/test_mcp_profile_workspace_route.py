"""``/mcp/w/{workspace_id}`` on an additional host profile (#3419).

The account has one workspace per additional host profile, and the endpoint of
the profile is ``/mcp``. An address that names a workspace belongs to the
default host profile: elsewhere it answers like a path that does not exist,
before the ``Origin`` check, a credential and a database session.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

import api.main as main
from api.main import app, http_exception_handler, memory_cloud_exception_handler
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from utils.exceptions import MemoryCloudException

ROUTE = "/mcp/w/{workspace_id}{path:path}"
WORKSPACE = str(uuid4())
METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
PATHS = [f"/mcp/w/{WORKSPACE}", f"/mcp/w/{WORKSPACE}/", "/mcp/w/not-a-uuid"]
HEADERS = [
    pytest.param({}, id="plain"),
    pytest.param({"Origin": "https://other.example"}, id="foreign-origin"),
    pytest.param({"Authorization": "Bearer opaque-token"}, id="credential"),
]


@pytest.fixture
def endpoint(monkeypatch) -> SimpleNamespace:
    """The application's own ``/mcp`` routes and exception handlers, alone."""
    alone = FastAPI()
    alone.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    alone.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    alone.router.routes.extend(
        route for route in app.router.routes if getattr(route, "path", "").startswith("/mcp")
    )
    state = SimpleNamespace(handled=[], opened=[])

    async def handled(scope: Any, _receive: Any, _send: Any) -> None:
        # It sends nothing: the route itself then answers 200.
        state.handled.append((scope["method"], scope["path"], scope.get("workspace_id_from_url")))

    def no_session() -> Any:
        state.opened.append("session")
        raise AssertionError("no database session expected")

    monkeypatch.setattr(main, "mcp_asgi_app", handled)
    monkeypatch.setattr("db.base._get_session_factory", no_session)

    def send(host: bytes, method: str, path: str, **kwargs: Any) -> Any:
        client = TestClient(alone, base_url=f"http://{host.decode()}")
        return client.request(method, path, follow_redirects=False, **kwargs)

    state.send = send
    return state


@pytest.mark.parametrize("headers", HEADERS)
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("method", METHODS)
def test_it_is_an_unknown_path_on_an_additional_profile(
    endpoint: SimpleNamespace, monkeypatch, method: str, path: str, headers: dict[str, str]
) -> None:
    use_profiles(monkeypatch, SECOND)
    unknown = endpoint.send(SECOND_HOST, method, "/no-such-path", headers=headers)
    answer = endpoint.send(SECOND_HOST, method, path, headers=headers)
    assert unknown.status_code == 404
    assert (answer.status_code, answer.content) == (404, unknown.content)
    assert dict(answer.headers) == dict(unknown.headers)
    assert (endpoint.handled, endpoint.opened) == ([], [])


@pytest.mark.parametrize(
    ("profiles", "host"),
    [
        pytest.param((), DEFAULT_HOST, id="empty"),
        pytest.param((), SECOND_HOST, id="empty-other-host"),
        pytest.param((LISTED,), b"listed.example.org", id="listed-host"),
        pytest.param((LISTED,), SECOND_HOST, id="listed-other-host"),
        pytest.param((SECOND,), DEFAULT_HOST, id="enabled-default-host"),
    ],
)
@pytest.mark.parametrize("method", METHODS)
def test_the_default_profile_serves_it(
    endpoint: SimpleNamespace, monkeypatch, profiles, host: bytes, method: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    for path in PATHS:
        assert endpoint.send(host, method, path).status_code == 200
    assert endpoint.handled == [
        (method, "/mcp/", WORKSPACE),
        (method, "/mcp/", WORKSPACE),
        (method, "/mcp/", "not-a-uuid"),
    ]


def test_the_route_is_not_in_the_api_document() -> None:
    (route,) = [route for route in app.router.routes if getattr(route, "path", "") == ROUTE]
    assert route.include_in_schema is False  # type: ignore[attr-defined]
    assert not [path for path in app.openapi()["paths"] if path.startswith("/mcp")]
