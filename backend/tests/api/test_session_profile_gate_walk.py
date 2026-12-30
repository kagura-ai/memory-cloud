"""Every route answers a session held for its host profile (#3390).

A black box over **every** route of the app, as the walk of
``tests/api/test_session_mfa_gate.py``: the same request is sent with a session
cookie whose account may not use the host profile (or whose decision could not
be read) and without a cookie.

- A refused session gets exactly the answer of a request without a cookie.
  The account list and the account switch are the only exceptions.
- An unreadable decision is 503 ``AUTH-304`` on every route that needs a user,
  the two exceptions included. A route that answers a missing user by its own
  means (the login redirect, the protocol's error, the MCP transport) does so
  here too, and a route a session gives nothing to does not notice.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from auth.session_grant import PROFILE_GATE_EXEMPT
from tests.api.test_session_mfa_gate import (
    BODIES,
    FORMS,
    NO_SESSION_AUTHORITY,
    NO_SESSION_AUTHORITY_MODULES,
    OWN_MEANS,
    _answer,
    _module,
    _routes,
    _send,
    _url,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import LISTED, use_access, use_profiles
from tests.auth._mfa_policy import set_policy

UNAVAILABLE = (503, "AUTH-304")


def _send_without_a_cookie(client: TestClient, method: str, path: str, route: Any) -> Any:
    client.cookies.clear()
    url = _url(method, path, route)
    key = (method, path)
    if key in FORMS:
        return client.request(method, url, data=FORMS[key], follow_redirects=False)
    if key in BODIES:
        return client.request(method, url, json=BODIES[key], follow_redirects=False)
    return client.request(method, url, follow_redirects=False)


def _mistake(
    key: tuple[str, str],
    route: Any,
    outcome: str,
    held: tuple[int, str | None],
    anonymous: tuple[int, str | None],
) -> str | None:
    """What is wrong with the answer to the held session, by the route's class."""
    if key in PROFILE_GATE_EXEMPT:
        if outcome == "unavailable":
            return None if held == UNAVAILABLE else f"expected {UNAVAILABLE}"
        reached = held != anonymous and held[0] not in (401, 403, 503)
        return None if reached else "expected to be reached"
    if key in OWN_MEANS:
        return None if held == anonymous else f"expected its own means, {anonymous}"
    if key in NO_SESSION_AUTHORITY or _module(route) in NO_SESSION_AUTHORITY_MODULES:
        return None if held != UNAVAILABLE else "pinned as no session authority but held"
    expected = UNAVAILABLE if outcome == "unavailable" else anonymous
    return None if held == expected else f"expected {expected}"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
def test_every_route_answers_a_session_held_for_its_profile(
    monkeypatch,
    stack,  # noqa: F811
    outcome,
):
    client, sessions = stack
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, LISTED)
    recorder = use_access(monkeypatch, {("u-gated", "default"): outcome}, default="allow")
    wrong: list[str] = []
    for method, path, route in _routes():
        anonymous = _answer(_send_without_a_cookie(client, method, path, route))
        held = _answer(_send(client, sessions, method, path, route, "pwd"))
        mistake = _mistake((method, path), route, outcome, held, anonymous)
        if mistake is not None:
            wrong.append(f"{method} {path}: {mistake}, got {held}")
    assert wrong == [], "\n".join(wrong)
    assert recorder.count("u-gated", "default") > 0
