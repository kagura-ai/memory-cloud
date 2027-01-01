"""Every route answers a session of an additional host profile (#3402).

A black box over **every** route of the app, as the walk of
``tests/api/test_session_profile_gate_walk.py``: the same request is sent on
the host of an additional profile without a cookie and with a session of that
profile whose account may use it.

- A route of the route scope gets the session: the cookie is read, the request
  is decided once and the session is renewed.
- Every other route answers exactly what it answers without a cookie, which for
  most of them is the 404 of an unknown path: the profile serves a closed list of
  routes (#3425). The session record is not read, not renewed and not changed, and
  no access decision is asked. The MCP endpoint is one of them: it signs a cookie in
  itself, on the default profile only (#3403). Its address that names a workspace
  (#3419) and the methods the transport does not know do not exist here.
"""

from __future__ import annotations

from collections import Counter
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
import config.settings as config_settings
from api.routes import auth as auth_routes
from auth import session as auth_session
from auth.profile_route_scope import PROFILE_SESSION_PATTERNS, PROFILE_SESSION_ROUTES
from auth.session import SESSION_COOKIE_NAME
from tests.api._profile_connection_routes import serve_connection_routes
from tests.api._profile_requests import SECOND_HOST
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    BODIES,
    FORMS,
    GATED,
    OWN_MEANS,
    RENEWAL_TTL,
    _answer,
    _quiet_db,
    _routes,
    _url,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import SECOND, recording_store, use_access, use_profiles
from tests.auth._mfa_policy import set_policy

HOST = SECOND_HOST.decode()
IN_SCOPE_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/api/v1/me/terms-acceptance"): {"version": "x"},
}
#: Method and route template, as the inventory names them.
IN_SCOPE = PROFILE_SESSION_ROUTES | PROFILE_SESSION_PATTERNS
MCP_MOUNTS = {key for key in OWN_MEANS if key[1].startswith("/mcp")}
#: The address that names a workspace is one of the default profile (#3419).
MCP_WORKSPACE = "/mcp/w/{workspace_id}{path:path}"


def _mcp_answer(method: str, path: str) -> tuple[int, str]:
    """What an MCP route answers here to a request without a credential."""
    if path == MCP_WORKSPACE or method in ("PUT", "PATCH"):
        return (404, "HTTP-404")
    return (401, "invalid_request")


def _class(key: tuple[str, str]) -> str:
    return "in scope" if key in IN_SCOPE else "outside"


def _body(client: TestClient, method: str, path: str, route: Any, answer: Any) -> bytes | None:
    """The whole answer without a cookie; None when it differs from one request to the next."""
    again = _send(client, method, path, route, None)
    return answer.content if again.content == answer.content else None


def _send(client: TestClient, method: str, path: str, route: Any, sid: str | None) -> Any:
    client.cookies.clear()
    if sid is not None:
        client.cookies.set(SESSION_COOKIE_NAME, sid)
    key = (method, path)
    extra: dict[str, Any] = {}
    if key in FORMS:
        extra["data"] = FORMS[key]
    elif key in BODIES or key in IN_SCOPE_BODIES:
        extra["json"] = {**BODIES, **IN_SCOPE_BODIES}[key]
    return client.request(
        method, _url(method, path, route), headers={"host": HOST}, follow_redirects=False, **extra
    )


@pytest.fixture
def walk(monkeypatch, stack) -> tuple[Any, ...]:  # noqa: F811
    """The client, a session store that records its commands, and the access decisions."""
    client, _sessions = stack
    serve_connection_routes(monkeypatch)
    # The custom-domain guard would answer the host of this test itself.
    monkeypatch.setattr(config_settings.get_settings(), "mcp_public_domains_enabled", False)
    # The consent page looks its client up in a synchronous session: there is none.
    no_client = MagicMock()
    no_client.query.return_value.filter_by.return_value.first.return_value = None
    monkeypatch.setattr("api.routes.oauth.get_sync_session", lambda: no_client)
    # The MCP endpoint opens a database session of its own.
    monkeypatch.setattr("db.base.get_db", _quiet_db)
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND)
    access = use_access(monkeypatch, default="allow")
    sessions, recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    monkeypatch.setattr(auth_routes, "_session_manager", sessions)
    # What a running application registers at start-up, for the readers that
    # ask for the store of the process.
    monkeypatch.setattr(auth_session, "_active_session_manager", sessions)
    return client, sessions, recorder, access


@pytest.mark.timeout(300)
def test_every_route_answers_a_session_of_an_additional_profile(walk):
    client, sessions, recorder, access = walk
    wrong: list[str] = []
    counted: Counter[str] = Counter()
    for method, path, route in _routes():
        kind = _class((method, path))
        counted[kind] += 1
        without = _send(client, method, path, route, None)
        anonymous = _answer(without)
        # One session per route: sign-out ends its own.
        sid = sessions.create_session(GATED, amr="pwd", host_profile="second")
        record = f"session:{sid}"
        recorder.fake.expire(record, AGED_TTL)
        stored = recorder.fake.get(record)
        recorder.commands.clear()
        access.calls.clear()

        response = _send(client, method, path, route, sid)
        held = _answer(response)

        on_the_session = [
            command
            for command in recorder.commands
            if command[1] == record or str(command[1]).startswith("user_sessions:")
        ]
        mistakes: list[str] = []
        if kind == "in scope":
            if held[0] >= 500:
                mistakes.append("failed")
            if ("get", record) not in on_the_session or ("expire", record) not in on_the_session:
                mistakes.append(f"not read and renewed: {on_the_session}")
            if access.calls != [("u-gated", "second")]:
                mistakes.append(f"decided {access.calls}")
        else:
            if (method, path) in MCP_MOUNTS and held != _mcp_answer(method, path):
                mistakes.append("not the MCP endpoint's answer without a credential")
            if held != anonymous:
                mistakes.append(f"answers {anonymous} without the cookie")
            elif (
                response.content != without.content
                and _body(client, method, path, route, without) is not None
            ):
                mistakes.append("answers another body without the cookie")
            if on_the_session:
                mistakes.append(f"sent {on_the_session}")
            if access.calls:
                mistakes.append(f"decided {access.calls}")
            if recorder.fake.get(record) != stored or recorder.fake.ttl(record) > AGED_TTL:
                mistakes.append("changed or renewed the session")
        wrong += [f"{method} {path}: {mistake}, got {held}" for mistake in mistakes]
        recorder.fake.delete(record)
    assert wrong == [], "\n".join(wrong)
    assert counted["in scope"] == len(IN_SCOPE)
    assert counted["outside"] > 400


#: What the route inventory leaves out.
NOT_WALKED = [
    *(
        (method, path)
        for method in ("HEAD", "OPTIONS")
        for _, path in sorted(PROFILE_SESSION_ROUTES)
    ),
    ("GET", "/openapi.json"),
    ("GET", "/docs/oauth2-redirect"),
]


@pytest.mark.parametrize(("method", "path"), NOT_WALKED)
def test_a_request_outside_the_inventory_reads_no_session(walk, method, path):
    client, sessions, recorder, access = walk
    sid = sessions.create_session(GATED, amr="pwd", host_profile="second")
    recorder.commands.clear()
    client.cookies.clear()
    without = client.request(method, path, headers={"host": HOST})
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    held = client.request(method, path, headers={"host": HOST})
    assert (held.status_code, held.content) == (without.status_code, without.content)
    assert recorder.commands == []
    assert access.calls == []


def test_the_sets_name_routes_of_the_application(monkeypatch):
    serve_connection_routes(monkeypatch)
    routes = {(method, path) for method, path, _route in _routes()}
    assert set(IN_SCOPE) <= routes
    assert MCP_MOUNTS and MCP_MOUNTS <= routes
    assert MCP_WORKSPACE in {path for _method, path in MCP_MOUNTS}
    assert not MCP_MOUNTS & set(IN_SCOPE)
