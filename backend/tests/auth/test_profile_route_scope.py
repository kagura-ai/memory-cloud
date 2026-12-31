"""The routes a web session reaches on an additional host profile (#3402).

The set is written out here: a change of it is a change of what a session of
an additional profile can do. What the middleware makes of it is tested in
``tests/api/test_profile_session_scope.py``, every route of the application in
``tests/api/test_profile_session_scope_walk.py``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import auth.profile_route_scope as scope_module
from api.middleware.session import SessionMiddleware
from auth.profile_route_scope import PROFILE_SESSION_ROUTES, session_route_in_scope
from auth.session_grant import PROFILE_GATE_EXEMPT
from tests.api._route_inventory import _iter_routes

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
]


def test_the_scope_is_exactly_these_six_routes():
    assert PROFILE_SESSION_ROUTES == frozenset(
        {
            ("GET", "/api/v1/auth/me"),
            ("POST", "/api/v1/auth/logout"),
            ("GET", "/api/v1/auth/accounts"),
            ("POST", "/api/v1/me/terms-acceptance"),
            ("GET", "/api/v1/oauth/authorize"),
            ("POST", "/api/v1/oauth/authorize"),
        }
    )


def test_every_route_of_the_scope_is_registered():
    registered = {(method, path) for method, path, *_ in _iter_routes()}
    assert PROFILE_SESSION_ROUTES - registered == set()


def test_no_route_of_the_scope_is_a_public_path():
    """The middleware reads no cookie on a public path."""
    assert {path for _method, path in PROFILE_SESSION_ROUTES} & set(
        SessionMiddleware.PUBLIC_PATHS
    ) == set()


@pytest.mark.parametrize(("method", "path"), [*sorted(PROFILE_SESSION_ROUTES), *OUTSIDE])
def test_the_default_profile_is_always_in_scope(method, path):
    assert session_route_in_scope("default", method, path)


def test_an_additional_profile_is_in_scope_on_the_listed_pairs_only():
    for method, path in PROFILE_SESSION_ROUTES:
        assert session_route_in_scope("second", method, path)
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
    assert imported == {"__future__", "typing", "config.host_profiles"}
