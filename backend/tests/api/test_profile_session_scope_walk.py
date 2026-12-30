"""Every route answers a session of an additional host profile (#3402).

A black box over **every** route of the app, as the walk of
``tests/api/test_session_profile_gate_walk.py``: the same request is sent on
the host of an additional profile without a cookie and with a session of that
profile whose account may use it.

- A route of the route scope gets the session: the cookie is read, the request
  is decided once and the session is renewed.
- Every other route answers exactly what it answers without a cookie. The
  session record is not read, not renewed and not changed, and no access
  decision is asked.
- The MCP endpoint reads the cookie itself, outside the session middleware,
  and what it makes of it there is not the subject of the route scope: only
  that it does not fail is asserted.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
import config.settings as config_settings
from api.routes import auth as auth_routes
from auth.profile_route_scope import PROFILE_SESSION_ROUTES
from auth.session import SESSION_COOKIE_NAME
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
MCP_MOUNTS = {key for key in OWN_MEANS if key[1].startswith("/mcp")}


def _class(key: tuple[str, str]) -> str:
    if key in PROFILE_SESSION_ROUTES:
        return "in scope"
    return "mcp" if key in MCP_MOUNTS else "outside"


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


@pytest.mark.timeout(300)
def test_every_route_answers_a_session_of_an_additional_profile(monkeypatch, stack):  # noqa: F811
    client, _sessions = stack
    # The custom-domain guard would answer the host of this test itself.
    monkeypatch.setattr(config_settings.get_settings(), "mcp_public_domains_enabled", False)
    # The MCP endpoint opens a database session of its own.
    monkeypatch.setattr("db.base.get_db", _quiet_db)
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND)
    access = use_access(monkeypatch, default="allow")
    sessions, recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    monkeypatch.setattr(auth_routes, "_session_manager", sessions)

    wrong: list[str] = []
    counted: Counter[str] = Counter()
    for method, path, route in _routes():
        kind = _class((method, path))
        counted[kind] += 1
        anonymous = _answer(_send(client, method, path, route, None))
        # One session per route: sign-out ends its own.
        sid = sessions.create_session(GATED, amr="pwd", host_profile="second")
        record = f"session:{sid}"
        recorder.fake.expire(record, AGED_TTL)
        stored = recorder.fake.get(record)
        recorder.commands.clear()
        access.calls.clear()

        held = _answer(_send(client, method, path, route, sid))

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
        elif kind == "mcp":
            if held[0] >= 500:
                mistakes.append("failed")
        else:
            if held != anonymous:
                mistakes.append(f"answers {anonymous} without the cookie")
            if on_the_session:
                mistakes.append(f"sent {on_the_session}")
            if access.calls:
                mistakes.append(f"decided {access.calls}")
            if recorder.fake.get(record) != stored or recorder.fake.ttl(record) > AGED_TTL:
                mistakes.append("changed or renewed the session")
        wrong += [f"{method} {path}: {mistake}, got {held}" for mistake in mistakes]
        recorder.fake.delete(record)
    assert wrong == [], "\n".join(wrong)
    assert counted["in scope"] == len(PROFILE_SESSION_ROUTES)
    assert counted["mcp"] == len(MCP_MOUNTS)


def test_the_classes_name_routes_of_the_application():
    routes = {(method, path) for method, path, _route in _routes()}
    assert set(PROFILE_SESSION_ROUTES) <= routes
    assert MCP_MOUNTS and MCP_MOUNTS <= routes
    assert not MCP_MOUNTS & set(PROFILE_SESSION_ROUTES)
