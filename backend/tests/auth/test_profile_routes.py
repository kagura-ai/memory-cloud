"""The closed list of routes an additional host profile serves (#3425)."""

from __future__ import annotations

import ast
import inspect
from dataclasses import replace
from typing import Any

import pytest

from api.routes.profile_start import register_profile_start_routes
from auth import profile_routes
from auth.profile_route_scope import PROFILE_SESSION_PATTERNS, PROFILE_SESSION_ROUTES
from auth.profile_routes import (
    PROFILE_ROUTE_PATTERNS,
    PROFILE_ROUTES,
    listed_methods,
    route_served,
)
from auth.profile_surfaces import _MCP_PATHS, OAUTH_SURFACE
from tests.api._profile_connection_routes import serve_connection_routes
from tests.api._route_inventory import _iter_routes
from tests.api.test_host_profile_gate import PROFILES, _settings
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    SECOND_GOOGLE,
    http_scope,
    use_google_clients,
    use_profiles,
)
from tests.auth.test_host_profile_resolver import _Untouchable
from tests.auth.test_oauth_surface_table import SPLIT

CONNECTION = "/api/v1/me/oauth/connections/{grant_id}"
GRANT_ID = "5f0c0f5e-7d2e-4b1a-9d0e-3c3f5b0f6a11"
ONE = CONNECTION.replace("{grant_id}", GRANT_ID)
CONTEXT = "/api/v1/contexts/{context_id}"
OF_A_CONTEXT = {
    f"{CONTEXT}/{rest}"
    for rest in ("tags", "measurements", "measurements/metrics", "measurements/series")
}
TAGS = f"/api/v1/contexts/{GRANT_ID}/tags"

ISSUER_ROWS = {
    ("POST", "/api/v1/oauth/token"),
    ("POST", "/api/v1/oauth/revoke"),
    ("POST", "/api/v1/oauth/introspect"),
    ("GET", "/.well-known/oauth-protected-resource/mcp"),
    ("GET", "/.well-known/oauth-protected-resource"),
    ("GET", "/.well-known/openid-configuration"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/mcp"),
    ("HEAD", "/mcp"),
    ("POST", "/mcp"),
    ("DELETE", "/mcp"),
    ("GET", "/mcp/"),
    ("HEAD", "/mcp/"),
    ("POST", "/mcp/"),
    ("DELETE", "/mcp/"),
}
BROWSER_ROWS = {
    ("GET", "/api/v1/oauth/authorize"),
    ("POST", "/api/v1/oauth/authorize"),
    ("GET", "/api/v1/auth/config"),
    ("GET", "/api/v1/auth/me"),
    ("GET", "/api/v1/auth/accounts"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/mfa/verify"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/auth/google/login"),
    ("GET", "/api/v1/auth/google/callback"),
    ("POST", "/api/v1/auth/signup/email/request"),
    ("POST", "/api/v1/auth/signup/email/preview"),
    ("POST", "/api/v1/auth/signup/email/complete"),
    ("POST", "/api/v1/auth/profile-start/preview"),
    ("POST", "/api/v1/auth/profile-start/confirm"),
    ("POST", "/api/v1/auth/password/reset-request"),
    ("POST", "/api/v1/auth/password/reset"),
    ("POST", "/api/v1/me/terms-acceptance"),
    ("GET", "/api/v1/me/oauth/connections"),
    ("GET", "/api/v1/contexts"),
    ("GET", "/api/v1/memory/list"),
    ("POST", "/api/v1/memory/reference"),
    ("GET", "/api/v1/workspace/usage/current"),
}
EXPECTED = {
    **dict.fromkeys(ISSUER_ROWS, "issuer"),
    **dict.fromkeys(BROWSER_ROWS, "browser"),
    ("GET", "/health"): "either",
}

MAIN = b"second.example.org"
WWW = b"www.second.example.org"
ALIAS = b"alias.second.example.org"
#: Two origins and a further name that is neither of them.
THREE_NAMES = replace(SPLIT, hosts=(*SPLIT.hosts, ALIAS.decode()))


def _served(host: bytes, method: str, path: str, profile: str = "second") -> bool:
    return route_served(profile, {**http_scope(host), "method": method, "path": path})


def with_ids(template: str) -> str:
    """An address of a listed template."""
    return template.replace("{grant_id}", GRANT_ID).replace("{context_id}", GRANT_ID)


def _requests() -> list[tuple[str, str, str]]:
    """``(method, path, origin)`` of every row, each pattern with an id."""
    return [
        *((method, path, origin) for (method, path), origin in PROFILE_ROUTES.items()),
        *(
            (method, with_ids(path), origin)
            for (method, path), origin in PROFILE_ROUTE_PATTERNS.items()
        ),
    ]


# --- the table ----------------------------------------------------------------------------------


def test_the_table() -> None:
    assert dict(PROFILE_ROUTES) == EXPECTED
    assert len(PROFILE_ROUTES) == 39
    assert dict(PROFILE_ROUTE_PATTERNS) == {
        ("DELETE", CONNECTION): "browser",
        **{("GET", path): "browser" for path in OF_A_CONTEXT},
    }
    for table in (PROFILE_ROUTES, PROFILE_ROUTE_PATTERNS):
        changed: Any = table
        with pytest.raises(TypeError):
            changed["GET", "/api/v1/workspaces"] = "browser"


def test_the_sets_of_the_routes_are_part_of_it() -> None:
    assert OAUTH_SURFACE.items() <= PROFILE_ROUTES.items()
    assert {path for (_, path), origin in PROFILE_ROUTES.items() if path.startswith("/mcp")} == (
        _MCP_PATHS
    )
    assert {PROFILE_ROUTES[key] for key in PROFILE_ROUTES if key[1] in _MCP_PATHS} == {"issuer"}
    assert dict.fromkeys(PROFILE_SESSION_ROUTES, "browser").items() <= PROFILE_ROUTES.items()
    assert dict.fromkeys(PROFILE_SESSION_PATTERNS, "browser").items() <= (
        PROFILE_ROUTE_PATTERNS.items()
    )


def test_every_row_names_a_route_of_the_application(monkeypatch) -> None:
    app = serve_connection_routes(monkeypatch)
    with monkeypatch.context() as environment:
        settings = _settings(environment, PROFILES)
    assert register_profile_start_routes(app, settings) is True
    registered = {
        (method, path)
        for method, path, route, _ in _iter_routes(include_mcp=True)
        for method in route.methods
    }
    for method, path in {*PROFILE_ROUTES, *PROFILE_ROUTE_PATTERNS}:
        named = "/mcp{path:path}" if path in _MCP_PATHS else path
        assert (method, named) in registered, (method, path)


def test_the_module_does_not_import_the_application() -> None:
    tree = ast.parse(inspect.getsource(profile_routes))
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert {module for module in modules if module and module.startswith(("auth", "config"))} == {
        "auth.host_profile",
        "auth.oauth_profile",
        "auth.profile_google",
        "auth.profile_route_scope",
        "config.host_profiles",
    }
    assert not {module for module in modules if module and module.split(".")[0] == "api"}


@pytest.mark.parametrize(
    ("path", "methods"),
    [
        ("/mcp", {"GET", "HEAD", "POST", "DELETE"}),
        ("/mcp/", {"GET", "HEAD", "POST", "DELETE"}),
        ("/api/v1/oauth/authorize", {"GET", "POST"}),
        ("/api/v1/auth/login", {"POST"}),
        ("/health", {"GET"}),
        (ONE, {"DELETE"}),
        (f"{ONE}\n", set()),
        ("/api/v1/contexts", {"GET"}),
        ("/api/v1/memory/reference", {"POST"}),
        (TAGS, {"GET"}),
        (f"/api/v1/contexts/{GRANT_ID}", set()),
        ("/api/v1/workspaces", set()),
        ("/no-such-path", set()),
    ],
)
def test_the_methods_of_a_path(path, methods) -> None:
    assert listed_methods(path) == frozenset(methods)


# --- the decision -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "hosts"),
    [
        (SECOND, {"browser": {MAIN}, "issuer": {MAIN}, "either": {MAIN}}),
        (THREE_NAMES, {"browser": {MAIN}, "issuer": {WWW}, "either": {MAIN, WWW}}),
    ],
    ids=["one-origin", "two-origins"],
)
def test_a_row_is_served_on_the_host_of_its_origin_only(monkeypatch, profile, hosts) -> None:
    use_profiles(monkeypatch, profile)
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    for method, path, origin in _requests():
        for asked in (method, "OPTIONS"):
            served = {host for host in (MAIN, WWW, ALIAS) if _served(host, asked, path)}
            assert served == hosts[origin], (asked, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        # Another method of a listed path.
        ("PUT", "/mcp"),
        ("PATCH", "/mcp"),
        ("GET", "/api/v1/auth/login"),
        ("HEAD", "/health"),
        ("HEAD", "/api/v1/auth/me"),
        ("GET", ONE),
        # Another spelling of a listed path.
        ("POST", "/mcp//"),
        ("POST", "/mcp/x"),
        ("POST", f"/mcp/w/{GRANT_ID}"),
        ("POST", "/mcp/public/x"),
        ("GET", "/api/v1/auth/me/"),
        ("GET", "//api/v1/auth/me"),
        ("GET", "/API/v1/auth/me"),
        ("GET", "/x/api/v1/auth/me"),
        ("DELETE", CONNECTION),
        ("DELETE", ONE.upper()),
        ("DELETE", CONNECTION.replace("{grant_id}", GRANT_ID.upper())),
        ("DELETE", f"{ONE}/"),
        ("DELETE", f"{ONE}\n"),
        ("GET", TAGS.replace(GRANT_ID, GRANT_ID.upper())),
        ("GET", TAGS.replace(GRANT_ID, f"{GRANT_ID}0")),
        ("GET", f"{TAGS}/"),
        ("GET", f"{CONTEXT}/tags"),
        # What changes, shares or administers the data that can be read.
        ("POST", "/api/v1/contexts"),
        ("PUT", f"/api/v1/contexts/{GRANT_ID}"),
        ("DELETE", f"/api/v1/contexts/{GRANT_ID}"),
        ("POST", "/api/v1/memory/remember"),
        ("POST", "/api/v1/memory/recall"),
        ("POST", "/api/v1/memory/forget"),
        ("POST", "/api/v1/memory/pinned"),
        ("GET", "/api/v1/workspace/usage/history"),
        # Not listed.
        ("GET", "/"),
        ("GET", "/readiness"),
        ("GET", "/openapi.json"),
        ("GET", "/.well-known/google-connected-apps"),
        ("GET", "/api/v1/auth/providers"),
        ("GET", "/no-such-path"),
        ("OPTIONS", "/api/v1/workspaces"),
        ("OPTIONS", "/no-such-path"),
    ],
)
def test_what_is_not_listed_is_closed(monkeypatch, method, path) -> None:
    use_profiles(monkeypatch, THREE_NAMES)
    assert not [host for host in (MAIN, WWW, ALIAS) if _served(host, method, path)]


@pytest.mark.parametrize("host", [b"SECOND.example.org", b"second.example.org:8443"])
def test_the_host_is_compared_by_name(monkeypatch, host) -> None:
    use_profiles(monkeypatch, THREE_NAMES)
    assert _served(host, "GET", "/api/v1/auth/me")
    assert not _served(host, "POST", "/mcp")


def test_the_default_profile_is_not_read(monkeypatch) -> None:
    scope: Any = _Untouchable()
    for profiles in ((), (LISTED,), (SPLIT,)):
        use_profiles(monkeypatch, *profiles)
        assert route_served("default", scope) is True


def test_an_id_without_an_enabled_entry_serves_nothing(monkeypatch) -> None:
    use_profiles(monkeypatch, LISTED)
    for method, path, _origin in _requests():
        assert not _served(b"listed.example.org", method, path, profile="listed")
        assert not _served(MAIN, method, path, profile="second")
        assert not _served(MAIN, method, path, profile="")
