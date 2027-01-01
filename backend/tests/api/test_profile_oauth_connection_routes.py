"""When the two connection routes exist, and what they answer (#3414).

The first part is about a deployment without a request for an additional host
profile: the registration, the default host and the OpenAPI document. The second
part asks the routes on the host of an additional profile, over a database
stand-in; ``tests/integration/test_oauth_connections_db.py`` has the rows.
"""

from __future__ import annotations

import ast
import copy
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.main as api_main
from api.main import app
from api.routes import profile_oauth_connections
from api.routes.profile_oauth_connections import register_profile_oauth_connection_routes
from auth.session import SESSION_COOKIE_NAME, SessionManager
from config.settings import get_settings
from db.base import get_db
from tests.api._profile_connection_routes import (
    CONNECTION_ROUTES,
    CONNECTIONS,
    ITEM,
    serve_connection_routes,
)
from tests.api._route_inventory import (
    _iter_routes,
    call_name,
    function_ast,
    route_dependency_calls,
)
from tests.api.test_host_profile_gate import PROFILES, _settings
from tests.api.test_profile_start_registration import _headers, _served
from tests.api.test_session_mfa_gate import GATED, RENEWAL_TTL, manager, stack  # noqa: F401
from tests.auth._host_profiles import LISTED, SECOND, recording_store, use_access, use_profiles
from tests.auth._mfa_policy import set_policy

GRANT_ID = "5f0c0f5e-7d2e-4b1a-9d0e-3c3f5b0f6a11"
ONE = f"{CONNECTIONS}/{GRANT_ID}"
MODELS = {"OAuthConnection", "OAuthConnectionPage"}


# --- the registration ---------------------------------------------------------------------------


@pytest.mark.parametrize("profiles", ["", "  ", "[]"])
def test_an_empty_setting_registers_nothing(monkeypatch, profiles) -> None:
    fresh = FastAPI()
    before = _served(fresh)
    settings = _settings(monkeypatch, profiles)
    assert register_profile_oauth_connection_routes(fresh, settings) is False
    assert _served(fresh) == before


def test_the_application_without_an_entry_has_no_such_route(stack) -> None:  # noqa: F811
    client, _ = stack
    assert not {path for _method, path, *_ in _iter_routes()} & {CONNECTIONS, ITEM}
    for method, path in (("GET", CONNECTIONS), ("DELETE", ONE)):
        assert client.request(method, path).status_code == 404


def test_a_listed_entry_registers_the_two_routes(monkeypatch) -> None:
    fresh = FastAPI()
    before = _served(fresh)
    settings = _settings(monkeypatch, PROFILES)
    assert register_profile_oauth_connection_routes(fresh, settings) is True
    assert _served(fresh) == [*before, *CONNECTION_ROUTES]


def test_main_registers_the_routes_after_the_list_of_the_default_profile() -> None:
    tree = ast.parse(Path(api_main.__file__).read_text(encoding="utf-8"))
    name = "register_profile_oauth_connection_routes"
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert [call_name(node) for node in calls].count(name) == 1
    statements = [ast.unparse(node) for node in tree.body]
    at = statements.index(f"profile_oauth_connections.{name}(app, settings)")
    assert statements[at - 1] == "app.include_router(me_oauth_grants.router, prefix='/api/v1')"


#: Everything a request of the two routes goes through: the profile, the session, the
#: database. No plan, capacity or slot rule is among them, by name of the callable.
DEPENDENCIES = {"require_additional_profile", "require_session_auth", "get_api_key", "get_db"}
#: What the handlers call themselves.
CALLS = {
    "list_oauth_connections": {
        "list_connections",
        "get_user_id",
        "request_profile_id",
        "OAuthConnectionPage",
        "OAuthConnection",
        "OAuthGrantSource",
    },
    "end_oauth_connection": {
        "revoke_grant",
        "get_user_id",
        "request_profile_id",
        "NotFoundException",
        "commit",
        "info",
        "str",
    },
}


def test_the_routes_pass_no_plan_capacity_or_slot_gate(monkeypatch) -> None:
    """Both work whatever the state of the workspace: they show and end an access."""
    serve_connection_routes(monkeypatch)
    found = [
        (route, extra)
        for method, path, route, extra in _iter_routes()
        if (method, path) in CONNECTION_ROUTES
    ]
    assert len(found) == 2
    for route, extra in found:
        assert {
            getattr(call, "__name__", type(call).__name__)
            for call in route_dependency_calls(route, extra)
        } == DEPENDENCIES
        handler = function_ast(route.endpoint)
        assert isinstance(handler, ast.Module)
        (function,) = handler.body
        assert isinstance(function, ast.AsyncFunctionDef)
        called = {
            call_name(node)
            for statement in function.body
            for node in ast.walk(statement)
            if isinstance(node, ast.Call)
        }
        assert called == CALLS[route.endpoint.__name__]


# --- the default host ---------------------------------------------------------------------------


def test_a_listed_deployment_answers_the_unknown_path(monkeypatch, stack) -> None:  # noqa: F811
    client, _ = stack
    use_profiles(monkeypatch, LISTED)
    listed_app = serve_connection_routes(monkeypatch)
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

    monkeypatch.setattr("db.redis.get_redis_client", _no_client)
    monkeypatch.setitem(listed_app.dependency_overrides, get_db, _no_database)

    for method, path in (
        ("GET", CONNECTIONS),
        ("GET", f"{CONNECTIONS}?limit=0&cursor=x"),
        ("DELETE", ONE),
        ("DELETE", f"{CONNECTIONS}/not-an-id"),
    ):
        unknown = client.request(method, "/api/v1/me/oauth/no-such-path")
        answer = client.request(method, path)
        assert (answer.status_code, answer.content) == (404, unknown.content), path
        assert _headers(answer) == _headers(unknown), path
    # As for every route: another method, and a trailing slash.
    for method, path in (("POST", CONNECTIONS), ("GET", ONE), ("DELETE", CONNECTIONS)):
        assert client.request(method, path).status_code == 405, path
    for method, path in (("GET", CONNECTIONS), ("DELETE", ONE)):
        slashed = client.request(method, f"{path}/", follow_redirects=False)
        assert slashed.status_code == 307
        assert slashed.headers["location"].endswith(path)
    assert used == []


def test_the_listed_openapi_document_adds_exactly_this(monkeypatch) -> None:
    monkeypatch.setattr(app, "openapi_schema", None)
    before = copy.deepcopy(app.openapi())
    after = serve_connection_routes(monkeypatch).openapi()

    added = {
        path: list(after["paths"][path]) for path in set(after["paths"]) - set(before["paths"])
    }
    assert added == {CONNECTIONS: ["get"], ITEM: ["delete"]}
    for path in added:
        del after["paths"][path]
    schemas = after["components"]["schemas"]
    assert set(schemas) - set(before["components"]["schemas"]) == MODELS
    for name in MODELS:
        del schemas[name]
    assert after == before


# --- the host of an additional profile ----------------------------------------------------------


@pytest.fixture
def served(monkeypatch, stack) -> Iterator[tuple[TestClient, SessionManager, Any]]:  # noqa: F811
    """The client on the host of ``second``, its session store and the database stand-in."""
    client, _ = stack
    serve_connection_routes(monkeypatch)
    # The custom-domain guard would answer the host of this test itself.
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    use_profiles(monkeypatch, SECOND)
    use_access(monkeypatch, default="allow")
    set_policy(monkeypatch, "off")
    sessions, _recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    result = MagicMock(rowcount=0)
    result.scalar_one_or_none.return_value = None
    result.all.return_value = []
    db = MagicMock(
        execute=AsyncMock(return_value=result),
        scalar=AsyncMock(return_value=None),
        commit=AsyncMock(),
    )

    async def _database() -> AsyncIterator[Any]:
        yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, _database)
    client.headers["host"] = "second.example.org"
    yield client, sessions, db


def _sign_in(client: TestClient, sessions: SessionManager, host_profile: str = "second") -> None:
    sid = sessions.create_session(GATED, amr="pwd", host_profile=host_profile)
    client.cookies.set(SESSION_COOKIE_NAME, sid)


BOTH = [("GET", CONNECTIONS), ("DELETE", ONE)]
NOT_SIGNED_IN = (401, "Not authenticated")


def _answer(client: TestClient, method: str, path: str, **send: Any) -> tuple[int, str]:
    response = client.request(method, path, **send)
    return response.status_code, response.json()["message"]


@pytest.mark.parametrize(("method", "path"), BOTH)
def test_without_a_usable_session_of_the_profile(monkeypatch, served, method, path) -> None:
    client, sessions, db = served
    assert _answer(client, method, path) == NOT_SIGNED_IN

    _sign_in(client, sessions, "default")
    assert _answer(client, method, path) == NOT_SIGNED_IN

    client.cookies.clear()
    _sign_in(client, sessions)
    use_access(monkeypatch, default="refuse")
    assert _answer(client, method, path) == NOT_SIGNED_IN

    use_access(monkeypatch, default="unavailable")
    response = client.request(method, path)
    assert (response.status_code, response.json()["error"]) == (503, "AUTH-304")
    db.execute.assert_not_called()


@pytest.mark.parametrize(("method", "path"), BOTH)
@pytest.mark.parametrize(
    ("token", "status"), [("kagura_" + "a" * 32, 401), ("an-oauth-access-token", 403)]
)
def test_a_bearer_credential_is_not_accepted(served, method, path, token, status) -> None:
    client, sessions, db = served
    _sign_in(client, sessions)
    headers = {"authorization": f"Bearer {token}"}
    assert client.request(method, path, headers=headers).status_code == status
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "item", [GRANT_ID.upper(), GRANT_ID.replace("-", ""), f"{{{GRANT_ID}}}", "not-an-id"]
)
def test_an_id_in_another_form_is_outside_the_session_scope(served, item) -> None:
    """The profile lists the route for an id in its canonical form only (#3425)."""
    client, sessions, db = served
    _sign_in(client, sessions)
    answer = client.delete(f"{CONNECTIONS}/{item}")
    unknown = client.get("/no-such-path")
    assert (answer.status_code, answer.content) == (404, unknown.content)
    assert answer.json() == {"error": "HTTP-404", "message": "Not Found", "details": {}}
    db.execute.assert_not_called()


def test_an_id_that_names_nothing(served) -> None:
    client, sessions, db = served
    _sign_in(client, sessions)
    answers = [client.delete(path) for path in (ONE, ONE.replace("5f0c", "6f0c"))]
    assert [answer.status_code for answer in answers] == [404, 404]
    assert answers[0].json() == {
        "error": "RES-001",
        "message": "OAuth connection not found",
        "details": {},
    }
    assert answers[0].content == answers[1].content
    db.commit.assert_not_called()


def test_an_account_without_a_connection(served) -> None:
    client, sessions, _db = served
    _sign_in(client, sessions)
    answer = client.get(CONNECTIONS)
    assert (answer.status_code, answer.json()) == (200, {"connections": [], "next_cursor": None})


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=x", f"cursor={'x' * 513}"])
def test_a_parameter_out_of_its_bounds(served, query) -> None:
    client, sessions, _db = served
    _sign_in(client, sessions)
    assert client.get(f"{CONNECTIONS}?{query}").status_code == 422


@pytest.mark.parametrize("cursor", ["", "garbage", "bnVsbA=="])
def test_a_cursor_that_is_not_one_of_the_list(served, cursor) -> None:
    client, sessions, _db = served
    _sign_in(client, sessions)
    answer = client.get(CONNECTIONS, params={"cursor": cursor})
    assert (answer.status_code, answer.json()["error"]) == (400, "cursor_invalid")


def test_the_log_line_names_no_client(monkeypatch, served) -> None:
    client, sessions, db = served
    _sign_in(client, sessions)
    db.execute.return_value.rowcount = 1
    log = MagicMock()
    monkeypatch.setattr(profile_oauth_connections, "logger", log)

    answer = client.delete(ONE)

    assert (answer.status_code, answer.content) == (204, b"")
    db.commit.assert_awaited_once()
    log.info.assert_called_once_with(
        "oauth_connection_ended",
        user_id=GATED["user_id"],
        host_profile="second",
        grant_id=GRANT_ID,
        tokens=1,
    )
