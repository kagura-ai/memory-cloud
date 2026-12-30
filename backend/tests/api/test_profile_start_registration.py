"""When the two start routes exist, and what they answer off a profile (#3401)."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

import api.main as api_main
from api.main import app
from api.routes.profile_start import register_profile_start_routes
from db.base import get_db
from services import profile_start
from tests.api.test_host_profile_gate import PROFILES, _settings
from tests.api.test_profile_start_pins import CASES, PREFIX, UNKNOWN_PATH, answered
from tests.api.test_session_mfa_gate import manager, stack  # noqa: F401
from tests.auth._host_profiles import LISTED, use_profiles

START_ROUTES = [("POST", f"{PREFIX}/preview"), ("POST", f"{PREFIX}/confirm")]
MODELS = {"ProfileStartPreviewResponse", "ProfileStartConfirmBody", "ProfileStartConfirmResponse"}


def _served(application: FastAPI) -> list[tuple[str, str]]:
    """``(method, path)`` per route, an included router read through its prefix."""
    served: list[tuple[str, str]] = []

    def walk(routes: list[Any], prefix: str) -> None:
        for route in routes:
            original = getattr(route, "original_router", None)
            if original is not None:
                walk(original.routes, prefix + route.include_context.prefix)
                continue
            served.extend((method, prefix + route.path) for method in sorted(route.methods))

    walk(application.routes, "")
    return served


@pytest.mark.parametrize("profiles", ["", "  ", "[]"])
def test_an_empty_setting_registers_nothing(monkeypatch, profiles) -> None:
    fresh = FastAPI()
    before = _served(fresh)
    assert register_profile_start_routes(fresh, _settings(monkeypatch, profiles)) is False
    assert _served(fresh) == before


def test_a_listed_entry_registers_the_two_routes(monkeypatch) -> None:
    fresh = FastAPI()
    before = _served(fresh)
    assert register_profile_start_routes(fresh, _settings(monkeypatch, PROFILES)) is True
    assert _served(fresh) == [*before, *START_ROUTES]


def test_main_registers_the_routes_after_the_link_confirmation_router() -> None:
    tree = ast.parse(Path(api_main.__file__).read_text(encoding="utf-8"))
    statements = [ast.unparse(node) for node in tree.body]
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and "register_profile_start_routes" in ast.unparse(node.func)
    ]
    assert len(calls) == 1
    at = statements.index("profile_start.register_profile_start_routes(app, settings)")
    assert statements[at - 1] == (
        "app.include_router(provider_link_confirm.router, prefix='/api/v1')"
    )


@pytest.fixture
def listed_app(monkeypatch) -> FastAPI:
    """``api.main.app`` with the routes registered as a non-empty setting does it.

    The application object is shared by the test process: its route list and its
    cached document are replaced for this test and restored afterwards.
    """
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    monkeypatch.setattr(app, "openapi_schema", None)
    use_profiles(monkeypatch, LISTED)
    assert register_profile_start_routes(app, _settings(monkeypatch, PROFILES)) is True
    return app


def test_a_listed_deployment_answers_the_unknown_path(monkeypatch, stack, listed_app) -> None:  # noqa: F811
    client, _ = stack
    used: list[str] = []

    def _no_client() -> Any:
        used.append("redis")
        raise AssertionError("no Redis command expected")

    class _NoStatement:
        def __getattr__(self, name: str) -> Any:
            used.append(name)
            raise AssertionError("no statement expected")

    async def _no_database() -> Any:
        yield _NoStatement()

    monkeypatch.setattr(profile_start, "get_redis_client", _no_client)
    monkeypatch.setattr("db.redis.get_redis_client", _no_client)
    monkeypatch.setitem(listed_app.dependency_overrides, get_db, _no_database)
    unknown = client.post("/api/v1/auth/no-such-path", json={})

    for name, case in CASES.items():
        status, body, cookie = answered(client, case)
        if case.method == "GET":
            assert (status, cookie) == (405, False), name
        elif name == "confirm, not JSON":
            # The body is parsed before the profile is checked.
            assert (status, cookie) == (422, False)
        else:
            assert (status, body, cookie) == UNKNOWN_PATH[name], name
            # Header for header, not only the body.
            answer = client.request(case.method, case.path, **case.send)
            assert _headers(answer) == _headers(unknown), name
    for _method, path in START_ROUTES:
        slashed = client.post(f"{path}/", json={}, follow_redirects=False)
        assert slashed.status_code == 307
        assert slashed.headers["location"].endswith(path)
    assert used == []


def _headers(response: Any) -> dict[str, str]:
    """The headers without the ones that differ per request."""
    per_request = {"x-request-id", "x-correlation-id", "x-response-time", "date", "traceparent"}
    return {name: value for name, value in response.headers.items() if name not in per_request}


def test_the_listed_openapi_document_adds_exactly_this(monkeypatch) -> None:
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    monkeypatch.setattr(app, "openapi_schema", None)
    before = copy.deepcopy(app.openapi())
    app.openapi_schema = None
    assert register_profile_start_routes(app, _settings(monkeypatch, PROFILES)) is True

    after = app.openapi()

    added = set(after["paths"]) - set(before["paths"])
    assert added == {path for _, path in START_ROUTES}
    for path in added:
        assert list(after["paths"][path]) == ["post"]
        del after["paths"][path]
    schemas = after["components"]["schemas"]
    assert set(schemas) - set(before["components"]["schemas"]) == MODELS
    for name in MODELS:
        del schemas[name]
    assert after == before
