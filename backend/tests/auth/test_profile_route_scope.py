"""The routes a web session reaches on an additional host profile (#3402).

The set is written out here: a change of it is a change of what a session of
an additional profile can do. What the middleware makes of it is tested in
``tests/api/test_profile_session_scope.py``, every route of the application in
``tests/api/test_profile_session_scope_walk.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from uuid import uuid4

import pytest

import auth.profile_route_scope as scope_module
from api.middleware.session import SessionMiddleware
from auth.profile_route_scope import (
    PROFILE_SESSION_PATTERNS,
    PROFILE_SESSION_ROUTES,
    session_route_in_scope,
)
from auth.session_grant import PROFILE_GATE_EXEMPT
from tests.api._profile_connection_routes import CONNECTIONS, ITEM, serve_connection_routes
from tests.api._route_inventory import _iter_routes

GRANT_ID = "5f0c0f5e-7d2e-4b1a-9d0e-3c3f5b0f6a11"
OUTSIDE = [
    ("HEAD", "/api/v1/auth/me"),
    ("POST", "/api/v1/auth/me"),
    ("OPTIONS", "/api/v1/auth/me"),
    ("get", "/api/v1/auth/me"),
    ("GET", "/api/v1/auth/me/"),
    ("GET", "/API/V1/AUTH/ME"),
    ("GET", "//api/v1/auth/me"),
    ("GET", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/accounts/switch"),
    ("GET", "/api/v1/me/terms-acceptance"),
    ("GET", "/api/v1/memories"),
    ("POST", "/mcp"),
    ("HEAD", "/api/v1/oauth/authorize"),
    ("GET", "/api/v1/oauth/authorize/"),
    ("POST", "/api/v1/oauth/token"),
    # The connections: the pairs the other way round, and the list of the default profile.
    ("DELETE", CONNECTIONS),
    ("POST", CONNECTIONS),
    ("GET", f"{CONNECTIONS}/"),
    ("GET", f"{CONNECTIONS}/{GRANT_ID}"),
    ("HEAD", f"{CONNECTIONS}/{GRANT_ID}"),
    ("delete", f"{CONNECTIONS}/{GRANT_ID}"),
    ("GET", "/api/v1/me/oauth/grants"),
    ("DELETE", f"/api/v1/me/oauth/grants/{GRANT_ID}"),
    # Another spelling of the id, and another shape of the path.
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID.upper()}"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID.replace('-', '')}"),
    ("DELETE", f"{CONNECTIONS}/{{{GRANT_ID}}}"),
    ("DELETE", f"{CONNECTIONS}/urn:uuid:{GRANT_ID}"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID[:-1]}"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID}0"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID[:-1]}\N{FULLWIDTH DIGIT ONE}"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID}/"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID}\n"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID}/{GRANT_ID}"),
    ("DELETE", f"{CONNECTIONS}/"),
    ("DELETE", f"{CONNECTIONS}//{GRANT_ID}"),
    ("DELETE", ITEM),
    ("DELETE", f"/root{CONNECTIONS}/{GRANT_ID}"),
]


def test_the_scope_is_exactly_these_routes():
    assert PROFILE_SESSION_ROUTES == frozenset(
        {
            ("GET", "/api/v1/auth/me"),
            ("POST", "/api/v1/auth/logout"),
            ("GET", "/api/v1/auth/accounts"),
            ("POST", "/api/v1/me/terms-acceptance"),
            ("GET", "/api/v1/oauth/authorize"),
            ("POST", "/api/v1/oauth/authorize"),
            ("GET", "/api/v1/me/oauth/connections"),
        }
    )
    assert PROFILE_SESSION_PATTERNS == frozenset(
        {("DELETE", "/api/v1/me/oauth/connections/{grant_id}")}
    )


def test_every_route_of_the_scope_is_registered(monkeypatch):
    serve_connection_routes(monkeypatch)
    registered = {(method, path) for method, path, *_ in _iter_routes()}
    assert (PROFILE_SESSION_ROUTES | PROFILE_SESSION_PATTERNS) - registered == set()


def test_no_route_of_the_scope_is_a_public_path():
    """The middleware reads no cookie on a public path."""
    paths = {path for _method, path in PROFILE_SESSION_ROUTES | PROFILE_SESSION_PATTERNS}
    assert paths & set(SessionMiddleware.PUBLIC_PATHS) == set()


@pytest.mark.parametrize(("method", "path"), [*sorted(PROFILE_SESSION_ROUTES), *OUTSIDE])
def test_the_default_profile_is_always_in_scope(method, path):
    assert session_route_in_scope("default", method, path)


def test_an_additional_profile_is_in_scope_on_the_listed_pairs_only():
    for method, path in PROFILE_SESSION_ROUTES:
        assert session_route_in_scope("second", method, path)
    for grant_id in (GRANT_ID, str(uuid4())):
        assert session_route_in_scope("second", "DELETE", f"{CONNECTIONS}/{grant_id}")
    assert [pair for pair in OUTSIDE if session_route_in_scope("second", *pair)] == []


def test_the_scope_shares_the_account_list_with_the_exempt_routes():
    """The account switch is reached by a held session of the default profile only."""
    assert PROFILE_SESSION_ROUTES & PROFILE_GATE_EXEMPT == {("GET", "/api/v1/auth/accounts")}


def test_the_module_imports_the_profile_settings_only():
    tree = ast.parse(Path(scope_module.__file__).read_text())
    imported = {
        name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in (
            [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module]
        )
    }
    assert imported == {"__future__", "re", "typing", "config.host_profiles"}
