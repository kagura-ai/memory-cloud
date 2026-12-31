"""Which OAuth routes an additional host profile serves, and on which host (#3411)."""

from __future__ import annotations

import inspect
from dataclasses import replace
from typing import Any

import pytest
from starlette.requests import Request

from auth.profile_surfaces import OAUTH_SURFACE, require_oauth_surface
from tests.auth._host_profiles import LISTED, SECOND, http_scope, use_profiles
from tests.auth.test_host_profile_resolver import _Untouchable
from utils.exceptions import SurfaceSwitchedOffError

pytestmark = pytest.mark.asyncio

#: ``second`` with an issuer origin of its own.
SPLIT = replace(SECOND, oauth_issuer="https://www.second.example.org")
MAIN_HOST = b"second.example.org"
WWW_HOST = b"www.second.example.org"
TOKEN = ("POST", "/api/v1/oauth/token")


def _request(host: bytes, method: str, path: str) -> Request:
    return Request({**http_scope(host), "method": method, "path": path})


async def _served(host: bytes, method: str, path: str) -> bool:
    try:
        await require_oauth_surface(_request(host, method, path))
    except SurfaceSwitchedOffError:
        return False
    return True


async def test_the_table() -> None:
    assert dict(OAUTH_SURFACE) == {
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
    table: Any = OAUTH_SURFACE
    with pytest.raises(TypeError):
        table["GET", "/api/v1/oauth/clients"] = "issuer"


async def test_the_dependency_runs_on_the_event_loop() -> None:
    assert inspect.iscoroutinefunction(require_oauth_surface)


@pytest.mark.parametrize("profiles", [(), (LISTED,)])
async def test_without_an_enabled_profile_the_request_is_not_read(monkeypatch, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    request: Any = _Untouchable()
    assert await require_oauth_surface(request) is None


@pytest.mark.parametrize(
    ("method", "path"), [TOKEN, ("GET", "/api/v1/oauth/clients"), ("GET", "/no-such-path")]
)
async def test_the_default_host_serves_every_path(monkeypatch, method, path) -> None:
    use_profiles(monkeypatch, SECOND)
    assert await _served(b"app.example.com", method, path)


@pytest.mark.parametrize(
    ("profile", "origin", "host"),
    [
        (SECOND, "issuer", MAIN_HOST),
        (SECOND, "browser", MAIN_HOST),
        (SPLIT, "issuer", WWW_HOST),
        (SPLIT, "browser", MAIN_HOST),
    ],
    ids=["one-host-issuer", "one-host-browser", "two-hosts-issuer", "two-hosts-browser"],
)
async def test_a_row_answers_on_the_host_of_its_origin_only(
    monkeypatch, profile, origin, host
) -> None:
    use_profiles(monkeypatch, profile)
    row = ("GET", "/api/v1/oauth/some-route")
    monkeypatch.setattr("auth.profile_surfaces.OAUTH_SURFACE", {row: origin})
    assert {name for name in (MAIN_HOST, WWW_HOST) if await _served(name, *row)} == {host}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/oauth/clients"),
        ("GET", "/api/v1/oauth/token"),
        ("POST", "/api/v1/oauth/token/"),
        ("POST", "/x/api/v1/oauth/token"),
        ("POST", "/oauth/token"),
    ],
    ids=["not-listed", "another-method", "trailing-slash", "under-a-prefix", "without-the-prefix"],
)
async def test_what_is_not_listed_is_closed(monkeypatch, method, path) -> None:
    use_profiles(monkeypatch, SECOND)
    assert await _served(MAIN_HOST, *TOKEN)
    with pytest.raises(SurfaceSwitchedOffError) as refused:
        await require_oauth_surface(_request(MAIN_HOST, method, path))
    assert (refused.value.status_code, refused.value.error_code, refused.value.message) == (
        404,
        "HTTP-404",
        "Not Found",
    )
