"""The OAuth surface of an additional host profile (#3405, #3411).

An additional host profile serves the OAuth routes ``SERVED`` names, each on one
host. Every other route of the OAuth server, the identity provider and the
discovery router belongs to the default host profile: on another one, and a
served route on another host of the profile, it answers like a path that does
not exist, before a database session or a Redis command. The other
documents under ``/.well-known/`` are served on every profile, and the
challenge of the MCP endpoint names the metadata document of the request's profile
(#3420). The settings parser enables no additional profile, so one is put in place
with ``use_profiles``.

The routers run on a small application of their own: this is the second line, behind the
closed list of routes the whole application applies first
(``tests/api/test_profile_closed_routes.py``, #3425).
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.main import (
    http_exception_handler,
    memory_cloud_exception_handler,
    request_validation_exception_handler,
)
from api.routes import oauth, oidc, well_known
from auth.audience_policy import ACCEPT, AUDIENCE_CLASSES, ROUTES, verdict
from auth.profile_surfaces import (
    OAUTH_SURFACE,
    require_default_profile,
    require_oauth_surface,
)
from config.settings import get_settings
from db.base import get_db
from mcp_server.transport import _bearer_challenge
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST
from tests.api._route_inventory import _iter_routes, route_dependency_calls
from tests.auth._host_profiles import LISTED, SECOND, recording_store, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT
from tests.integration._oauth_profile_pins import AsyncRedisRecorder
from utils.exceptions import MemoryCloudException

SRC = Path(__file__).resolve().parents[2] / "src"
ALIAS_HOST = b"www.second.example.org"
MODULES = {"api.routes.oauth", "api.routes.oidc", "api.routes.well_known"}
TOKEN = "0123456789abcdef"
VALUES = {"{client_id}": "some-client", "{token}": TOKEN}

#: The routes an additional profile serves -> the origin whose host serves them.
SERVED: dict[tuple[str, str], str] = {
    ("GET", "/api/v1/oauth/authorize"): "browser",
    ("POST", "/api/v1/oauth/authorize"): "browser",
    ("POST", "/api/v1/oauth/token"): "issuer",
    ("POST", "/api/v1/oauth/revoke"): "issuer",
    ("POST", "/api/v1/oauth/introspect"): "issuer",
    ("GET", "/.well-known/oauth-protected-resource/mcp"): "issuer",
    ("GET", "/.well-known/oauth-protected-resource"): "issuer",
    ("GET", "/.well-known/openid-configuration"): "issuer",
    ("GET", "/.well-known/oauth-authorization-server"): "issuer",
}
#: Every route that belongs to the default host profile: method, path of the application.
CLOSED: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/oauth/clients"),
        ("POST", "/api/v1/oauth/clients"),
        ("POST", "/api/v1/oauth/register"),
        ("GET", "/api/v1/oauth/clients/{client_id}"),
        ("PUT", "/api/v1/oauth/clients/{client_id}"),
        ("DELETE", "/api/v1/oauth/clients/{client_id}"),
        ("POST", "/api/v1/oauth/clients/{client_id}/hide"),
        ("POST", "/api/v1/oauth/clients/{client_id}/regenerate-secret"),
        ("GET", "/api/v1/oauth/providers"),
        ("POST", "/api/v1/oauth/token/"),
        ("POST", "/api/v1/oauth/device/authorize"),
        ("POST", "/api/v1/oauth/device/verify"),
        ("POST", "/api/v1/oauth/device/audit-unauth"),
        ("POST", "/api/v1/oauth/device/confirm"),
        ("GET", "/oidc/.well-known/openid-configuration"),
        ("GET", "/oidc/jwks"),
        ("GET", "/oidc/authorize"),
        ("POST", "/oidc/authorize"),
        ("POST", "/oidc/token"),
        ("GET", "/oidc/userinfo"),
        ("POST", "/oidc/revoke"),
    }
)
#: The documents of the discovery router that are served on every host profile.
OPEN_DOCUMENTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/.well-known/kmc-sync-configuration"),
        ("GET", "/.well-known/google-connected-apps"),
        ("GET", "/.well-known/muse-challenge/{token}"),
    }
)
#: Closed routes with a body model: a body that is not JSON is malformed before the 404.
WITH_BODY_MODEL: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/oauth/clients"),
        ("POST", "/api/v1/oauth/register"),
        ("PUT", "/api/v1/oauth/clients/{client_id}"),
        ("POST", "/api/v1/oauth/device/verify"),
        ("POST", "/api/v1/oauth/device/audit-unauth"),
        ("POST", "/api/v1/oauth/device/confirm"),
    }
)


def _filled(path: str) -> str:
    for name, value in VALUES.items():
        path = path.replace(name, value)
    return path


def _unknown(path: str) -> str:
    """A path of the same prefix that no route has."""
    prefix = next(p for p in ("/api/v1/oauth", "/oidc", "/.well-known") if path.startswith(p))
    return f"{prefix}/no-such-path"


@pytest.fixture
def surface(monkeypatch) -> SimpleNamespace:
    """The three routers alone; every way to a database session is recorded and fails."""
    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)  # type: ignore[arg-type]
    app.include_router(oauth.router, prefix="/api/v1")
    app.include_router(oidc.router, prefix="/oidc")
    app.include_router(well_known.router, prefix="/.well-known")
    opened: list[str] = []

    async def no_database():
        opened.append("async")
        raise AssertionError("no database session expected")
        yield

    def no_sync_session() -> Any:
        opened.append("sync")
        raise AssertionError("no database session expected")

    app.dependency_overrides[get_db] = no_database
    monkeypatch.setattr(oauth, "get_sync_session", no_sync_session)
    monkeypatch.setattr(oidc, "get_sync_session", no_sync_session)
    _, store = recording_store(monkeypatch, 3600)
    redis = AsyncRedisRecorder()
    monkeypatch.setattr("db.redis.get_redis_client", lambda: redis)
    use_profiles(monkeypatch, SECOND)

    def send(host: bytes, method: str, path: str, **kwargs: Any) -> Any:
        client = TestClient(app, base_url=f"http://{host.decode()}", raise_server_exceptions=False)
        return client.request(method, path, follow_redirects=False, **kwargs)

    def body(method: str) -> dict[str, Any]:
        return {} if method == "GET" else {"json": {}}

    def touched() -> list[Any]:
        return [*opened, *store.commands, *redis.commands]

    return SimpleNamespace(app=app, send=send, body=body, touched=touched)


# --- the routes ------------------------------------------------------------------------


def _placed() -> list[tuple[tuple[str, str], Any, tuple[Any, ...]]]:
    """``((method, path), route, include-time dependencies)`` of the three modules."""
    return [
        ((method, path), route, extra)
        for method, path, route, extra in _iter_routes()
        if getattr(route.endpoint, "__module__", "") in MODULES
    ]


def test_every_route_of_the_three_modules_is_placed() -> None:
    found = [pair for pair, _, _ in _placed()]
    assert sorted(found) == sorted([*CLOSED, *SERVED, *OPEN_DOCUMENTS])
    assert len(found) == len(set(found))
    assert dict(OAUTH_SURFACE) == SERVED
    assert WITH_BODY_MODEL <= CLOSED


def test_each_route_has_the_dependency_of_its_module() -> None:
    for pair, route, extra in _placed():
        calls = route_dependency_calls(route, extra)
        found = [c for c in (require_oauth_surface, require_default_profile) if c in calls]
        if pair in OPEN_DOCUMENTS:
            assert found == [], pair
        elif route.endpoint.__module__ == "api.routes.oidc":
            assert found == [require_default_profile], pair
        else:
            assert found == [require_oauth_surface], pair


@pytest.mark.parametrize("host", [SECOND_HOST, ALIAS_HOST])
@pytest.mark.parametrize(("method", "path"), sorted(CLOSED))
def test_a_closed_route_is_an_unknown_path_on_another_profile(surface, method, path, host) -> None:
    unknown = surface.send(host, method, _unknown(path), **surface.body(method))
    answer = surface.send(host, method, _filled(path), **surface.body(method))

    assert answer.status_code == unknown.status_code == 404
    assert answer.content == unknown.content
    assert answer.headers == unknown.headers
    assert surface.touched() == []


def test_the_required_query_is_not_asked_first(surface) -> None:
    path = "/api/v1/oauth/authorize"
    answer = surface.send(ALIAS_HOST, "GET", path)
    assert answer.status_code == 404
    assert answer.content == surface.send(ALIAS_HOST, "GET", _unknown(path)).content
    # On a host that serves the page the same request lacks a parameter.
    for host in (DEFAULT_HOST, SECOND_HOST):
        assert surface.send(host, "GET", path).status_code == 422


@pytest.mark.parametrize(("method", "path"), sorted(CLOSED))
def test_a_body_that_is_not_json_is_malformed_before_the_404(surface, method, path) -> None:
    """The body is parsed before the profile is checked (``docs/deployment.md`` says so)."""
    answer = surface.send(
        SECOND_HOST,
        method,
        _filled(path),
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == (422 if (method, path) in WITH_BODY_MODEL else 404)
    assert surface.touched() == []


@pytest.mark.parametrize("profiles", [(), (LISTED,)])
@pytest.mark.parametrize(("method", "path"), sorted(CLOSED | set(SERVED)))
def test_the_default_profile_reaches_every_route(
    surface, monkeypatch, method, path, profiles
) -> None:
    use_profiles(monkeypatch, *profiles)
    unknown = surface.send(DEFAULT_HOST, method, _unknown(path), **surface.body(method))
    answer = surface.send(DEFAULT_HOST, method, _filled(path), **surface.body(method))
    assert (answer.status_code, answer.content) != (unknown.status_code, unknown.content)


@pytest.mark.parametrize(
    ("profile", "issuer_host"),
    [(SECOND, SECOND_HOST), (SPLIT, ALIAS_HOST)],
    ids=["one-host", "two-hosts"],
)
@pytest.mark.parametrize(("method", "path"), sorted(SERVED))
def test_a_served_route_answers_on_its_host_only(
    surface, monkeypatch, method, path, profile, issuer_host
) -> None:
    use_profiles(monkeypatch, profile)
    host = issuer_host if SERVED[method, path] == "issuer" else SECOND_HOST
    (other_host,) = {SECOND_HOST, ALIAS_HOST} - {host}
    body = surface.body(method)

    unknown = surface.send(other_host, method, _unknown(path), **body)
    elsewhere = surface.send(other_host, method, path, **body)
    assert elsewhere.status_code == unknown.status_code == 404
    assert elsewhere.content == unknown.content
    assert elsewhere.headers == unknown.headers
    assert surface.touched() == []

    answer = surface.send(host, method, path, **body)
    assert (answer.status_code, answer.content) != (unknown.status_code, unknown.content)


def test_a_route_that_is_not_listed_is_closed(surface) -> None:
    router = APIRouter(prefix="/api/v1/oauth", dependencies=[Depends(require_oauth_surface)])

    @router.get("/added")
    async def added() -> dict[str, bool]:
        return {"served": True}

    surface.app.include_router(router)
    path = "/api/v1/oauth/added"
    assert surface.send(DEFAULT_HOST, "GET", path).json() == {"served": True}
    unknown = surface.send(SECOND_HOST, "GET", _unknown(path))
    answer = surface.send(SECOND_HOST, "GET", path)
    assert (answer.status_code, answer.content) == (404, unknown.content)
    assert unknown.status_code == 404


def test_the_stand_ins_see_a_request_of_the_default_profile(surface) -> None:
    """What the closed routes must leave untouched is where a served route goes."""
    surface.send(
        DEFAULT_HOST, "POST", "/api/v1/oauth/device/authorize", data={"client_id": "some-client"}
    )
    surface.send(DEFAULT_HOST, "POST", "/api/v1/oauth/device/audit-unauth", json={})
    touched = surface.touched()
    assert "sync" in touched
    assert any(isinstance(item, tuple) for item in touched)


@pytest.mark.parametrize(("method", "path"), sorted(OPEN_DOCUMENTS))
def test_the_other_documents_are_served_on_every_profile(
    surface, monkeypatch, method, path
) -> None:
    monkeypatch.setattr(get_settings(), "google_connected_apps_verification_tokens", TOKEN)
    monkeypatch.setattr(get_settings(), "muse_challenge_tokens", TOKEN)
    default = surface.send(DEFAULT_HOST, method, _filled(path))
    additional = surface.send(SECOND_HOST, method, _filled(path))
    assert default.status_code == additional.status_code == 200
    assert default.content == additional.content


# --- the challenge -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"error": "invalid_token", "error_description": "Invalid or expired Bearer token"},
        {
            "error": "insufficient_scope",
            "error_description": "This tool needs the memory:write scope",
            "scope": "memory:read memory:write",
        },
    ],
)
def test_the_challenge_names_the_metadata_of_its_own_profile(monkeypatch, attributes) -> None:
    use_profiles(monkeypatch, SPLIT)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    default = _bearer_challenge(**attributes)
    assert _bearer_challenge(host_profile="default", **attributes) == default
    additional = _bearer_challenge(host_profile="second", **attributes)
    given = "".join(f', {name}="{value}"' for name, value in attributes.items())
    base_url = get_settings().frontend_url.strip().rstrip("/")
    document = "/.well-known/oauth-protected-resource"
    assert default.decode() == (
        f'Bearer realm="Kagura Memory Cloud"{given}, resource_metadata="{base_url}{document}"'
    )
    assert additional.decode() == (
        f'Bearer realm="second.example.org"{given}, '
        f'resource_metadata="https://www.second.example.org{document}/mcp"'
    )


def _challenge_calls() -> list[tuple[str, str, str | None]]:
    """``(file, function, host_profile argument)`` of every call under ``src``."""
    found: list[tuple[str, str, str | None]] = []

    def visit(node: ast.AST, file: str, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "_bearer_challenge":
                given = {kw.arg: ast.unparse(kw.value) for kw in node.keywords}
                found.append((file, function, given.get("host_profile")))
        for child in ast.iter_child_nodes(node):
            visit(child, file, function)

    for path in sorted(SRC.rglob("*.py")):
        visit(ast.parse(path.read_text(encoding="utf-8")), str(path.relative_to(SRC)), "")
    return found


def test_every_challenge_is_built_for_a_profile() -> None:
    file = "mcp_server/transport.py"
    assert _challenge_calls() == [
        (file, "_reject_insufficient_scope", "host_profile"),
        (file, "mcp_asgi_app", "host_profile"),
        (file, "mcp_asgi_app", "host_profile"),
    ]
    # The calls judged by their scope on an additional profile are those of one kind of token.
    accepted = [
        (route, audience)
        for route in ROUTES
        for audience in AUDIENCE_CLASSES
        if verdict(route, "additional", audience) == ACCEPT
    ]
    assert accepted == [("mcp", "profile_mcp")]
