"""The host profile access decision of a REST request with a session cookie (#3390).

While a host profile is listed, ``SessionMiddleware`` reads the session
without renewing it and asks once whether the active account may use the
profile of the request:

- ``allow``: the sign-in policy applies as before, and the lifetime is renewed
  once the request is admitted;
- ``refuse`` or ``start``: the session is held. The request has no user and no
  user id, nothing is renewed or rewritten, and the sign-in policy is not
  asked. The account list and the account switch are reached all the same,
  without a renewal;
- ``unavailable``, or a decision that raises: held, on those two routes too.

With no profile listed the decision is not asked.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import config.settings as config_settings
from api.main import app
from api.routes import oidc as oidc_routes
from auth.session import SESSION_COOKIE_NAME, SessionManager, is_container
from auth.session_grant import PROFILE_GATE_EXEMPT
from auth.sign_in_policy import ENROLMENT_ROUTES
from tests.api._profile_gate import probe_app
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    OTHER,
    QUERIES,
    RENEWAL_TTL,
    RecordingRedis,
    _age,
    _answer,
    _full_verdict,
    _is_renewed,
    _renewing_read,
    _verdict,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    AccessRecorder,
    recording_store,
    use_access,
    use_profiles,
)
from tests.auth._mfa_policy import IN_SCOPE_NO_FACTOR, no_policy_db, patch_state, set_policy
from tests.auth.session_store_pins.request_paths import ACCESS_TREATMENT
from tests.auth.session_store_pins.treatments import BEHIND_REQUEST_DECISION, DECIDES

Store = tuple[SessionManager, RecordingRedis]

LIST = ("GET", "/api/v1/auth/accounts")
SWITCH = ("POST", "/api/v1/auth/accounts/switch")
ONE_DECISION = [("u-gated", "default")]

ADMITTED = {
    "user": "u-gated",
    "user_id": "u-gated",
    "mfa_gate": "unset",
    "mfa_check": False,
    "profile_gate": "unset",
}


def _held(gate: str) -> dict[str, Any]:
    return {
        "user": "unset",
        "user_id": None,
        "mfa_gate": "unset",
        "mfa_check": False,
        "profile_gate": gate,
    }


@pytest.fixture
def store(monkeypatch) -> Store:
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    use_profiles(monkeypatch, LISTED)
    return recording_store(monkeypatch, RENEWAL_TTL)


def _decide(monkeypatch, outcome: str) -> AccessRecorder:
    return use_access(monkeypatch, {("u-gated", "default"): outcome}, default="allow")


def _aged(store: Store, profile: str = "default") -> str:
    sessions, redis = store
    sid = sessions.create_session(GATED, amr="pwd", host_profile=profile)
    _age(redis, sid)
    return sid


def _send(
    store: Store,
    sid: str | None,
    method: str = "GET",
    path: str = "/probe",
    *,
    host: str = "app.example.org",
) -> dict[str, Any]:
    """What the probe at ``method path`` sees of a request with the cookie ``sid``."""
    routes = [] if path == "/probe" else [(method, path)]
    probe, seen = probe_app(store[0], routes)
    client = TestClient(probe, raise_server_exceptions=True)
    if sid is not None:
        client.cookies.set(SESSION_COOKIE_NAME, sid)
    assert client.request(method, path, headers={"host": host}).status_code == 200
    assert len(seen) == 1
    return seen[0]


# --- the outcomes --------------------------------------------------------------------


def test_an_allowed_session_is_read_then_renewed_once(monkeypatch, store):
    recorder = _decide(monkeypatch, "allow")
    sid = _aged(store)
    assert _send(store, sid) == ADMITTED
    assert store[1].commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(store[1], sid)
    assert recorder.calls == ONE_DECISION


@pytest.mark.parametrize(
    ("outcome", "gate"),
    [
        ("refuse", "refused"),
        ("start", "refused"),
        ("something new", "refused"),
        ("unavailable", "unavailable"),
    ],
)
def test_any_other_outcome_holds_the_session(monkeypatch, store, outcome, gate):
    recorder = _decide(monkeypatch, outcome)
    sid = _aged(store)
    before = store[1].fake.get(f"session:{sid}")
    assert _send(store, sid) == _held(gate)
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)
    assert before is not None and store[1].fake.get(f"session:{sid}") == before
    assert recorder.calls == ONE_DECISION


def test_a_decision_that_raises_is_unavailable_never_a_500(monkeypatch, store, caplog):
    decision = AsyncMock(side_effect=RuntimeError("u-gated: bug"))
    monkeypatch.setattr("api.middleware.session.request_profile_access", decision)
    sid = _aged(store)
    with caplog.at_level(logging.INFO, logger="api.middleware.session"):
        assert _send(store, sid) == _held("unavailable")
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)
    lines = [r.getMessage() for r in caplog.records if r.name == "api.middleware.session"]
    assert lines == [
        "host_profile_gate_check_failed: RuntimeError",
        "host_profile_session_held: outcome=unavailable method=GET path=/probe",
    ]


# --- the sign-in policy comes after ------------------------------------------------------


@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
def test_a_held_session_is_not_judged_by_the_sign_in_policy(monkeypatch, store, outcome):
    set_policy(monkeypatch, "all")
    policy_db = patch_state(monkeypatch, IN_SCOPE_NO_FACTOR)
    _decide(monkeypatch, outcome)
    sid = _aged(store)
    seen = _send(store, sid)
    assert seen["mfa_check"] is False and seen["mfa_gate"] == "unset"
    assert policy_db.opened == 0


def test_an_allowed_session_goes_on_to_the_sign_in_policy(monkeypatch, store):
    recorder = _decide(monkeypatch, "allow")
    sid = _aged(store)

    _verdict(monkeypatch, "enrol")
    assert _send(store, sid) == {
        "user": "unset",
        "user_id": "u-gated",
        "mfa_gate": "enrol",
        "mfa_check": True,
        "profile_gate": "unset",
    }
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)

    _full_verdict(monkeypatch)
    store[1].commands.clear()
    assert _send(store, sid) == {**ADMITTED, "mfa_check": True}
    # One renewal, not one per check.
    assert store[1].commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(store[1], sid)
    assert recorder.calls == ONE_DECISION * 2


# --- the two exceptions -------------------------------------------------------------------


@pytest.mark.parametrize("route", [LIST, SWITCH])
@pytest.mark.parametrize("outcome", ["refuse", "start"])
def test_the_exempt_routes_pass_a_refused_session_without_renewing(
    monkeypatch, store, caplog, route, outcome
):
    recorder = _decide(monkeypatch, outcome)
    sid = _aged(store)
    with caplog.at_level(logging.INFO, logger="api.middleware.session"):
        assert _send(store, sid, *route) == ADMITTED
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)
    assert "host_profile_session_held" not in caplog.text
    assert recorder.calls == ONE_DECISION


@pytest.mark.parametrize("route", [LIST, SWITCH])
def test_the_exempt_routes_renew_an_allowed_session(monkeypatch, store, route):
    _decide(monkeypatch, "allow")
    sid = _aged(store)
    assert _send(store, sid, *route) == ADMITTED
    assert _is_renewed(store[1], sid)


@pytest.mark.parametrize("route", [LIST, SWITCH])
def test_an_exempt_route_is_held_when_the_decision_is_unreadable(monkeypatch, store, route):
    _decide(monkeypatch, "unavailable")
    sid = _aged(store)
    assert _send(store, sid, *route) == _held("unavailable")
    assert not _is_renewed(store[1], sid)


@pytest.mark.parametrize("route", [LIST, SWITCH])
def test_an_exempt_route_still_meets_the_sign_in_policy(monkeypatch, store, route):
    _decide(monkeypatch, "refuse")
    sid = _aged(store)

    _verdict(monkeypatch, "reauth")
    seen = _send(store, sid, *route)
    assert (seen["user"], seen["mfa_gate"]) == ("unset", "reauth")
    assert not _is_renewed(store[1], sid)

    # Admitted by the policy: reached, and still not renewed.
    _full_verdict(monkeypatch)
    store[1].commands.clear()
    assert _send(store, sid, *route) == {**ADMITTED, "mfa_check": True}
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)


@pytest.mark.parametrize(
    "route",
    [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/accounts"),
        ("GET", "/api/v1/auth/accounts/switch"),
        ("GET", "/api/v1/auth/accounts/"),
    ],
)
def test_the_exemption_is_exact(monkeypatch, store, route):
    _decide(monkeypatch, "refuse")
    assert _send(store, _aged(store), *route) == _held("refused")


@pytest.mark.parametrize("character", ["%09", "%0A", "%0D"])
@pytest.mark.parametrize("route", [LIST, SWITCH])
def test_the_exemption_is_for_the_path_the_router_matches(
    monkeypatch,
    stack,  # noqa: F811
    caplog,
    route,
    character,
):
    """``request.url`` drops a tab or line break of the path; the router does not."""
    client, sessions = stack
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, LISTED)
    _decide(monkeypatch, "refuse")
    client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    method, path = route
    body = {"json": {"user_id": "u-gated"}} if method == "POST" else {}
    for position in range(1, len(path) + 1):
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="api.middleware.session"):
            answer = client.request(method, path[:position] + character + path[position:], **body)
        assert answer.status_code in (401, 404), position
        (line,) = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("host_profile_session_held:")
        ]
        # One line: the logged path carries no line break.
        assert line == f"host_profile_session_held: outcome=refuse method={method} path={path}"


def test_the_exempt_routes_are_the_two_container_routes():
    assert PROFILE_GATE_EXEMPT == {LIST, SWITCH}
    assert PROFILE_GATE_EXEMPT <= set(ENROLMENT_ROUTES)


# --- what is asked, and when -----------------------------------------------------------------


def test_the_decision_is_for_the_active_account_on_the_requests_profile(monkeypatch, store):
    recorder = use_access(monkeypatch, default="allow")
    sessions, _redis = store
    sid = sessions.create_session(OTHER, amr="oauth")
    assert sessions.add_account(sid, GATED, amr="pwd")
    assert _send(store, sid)["user"] == "u-gated"
    assert recorder.calls == [("u-gated", "default")]

    use_profiles(monkeypatch, SECOND)
    recorder.calls.clear()
    sid = _aged(store, "second")
    assert (
        _send(store, sid, "GET", "/api/v1/auth/me", host="second.example.org")["user"] == "u-gated"
    )
    assert recorder.calls == [("u-gated", "second")]


def test_what_is_no_session_is_not_decided(monkeypatch, store):
    recorder = use_access(monkeypatch)
    _sessions, redis = store
    use_profiles(monkeypatch, SECOND)

    elsewhere = _aged(store, "second")
    assert _send(store, elsewhere) == _held("unset")
    assert redis.commands == [("get", f"session:{elsewhere}")]

    redis.commands.clear()
    assert _send(store, "no-such-session") == _held("unset")
    assert redis.commands == [("get", "session:no-such-session")]

    redis.commands.clear()
    assert _send(store, None) == _held("unset")
    sid = _aged(store)
    assert _send(store, sid, "GET", "/health") == _held("unset")
    assert redis.commands == []
    assert recorder.calls == []


def test_without_a_profile_the_decision_is_not_asked(monkeypatch, store):
    use_profiles(monkeypatch)
    decision = AsyncMock(side_effect=AssertionError("no decision expected"))
    monkeypatch.setattr("api.middleware.session.request_profile_access", decision)
    sid = _aged(store)
    assert _send(store, sid) == ADMITTED
    assert store[1].commands == _renewing_read(sid)
    decision.assert_not_awaited()


def test_a_held_session_is_logged_once(monkeypatch, store, caplog):
    _decide(monkeypatch, "refuse")
    sid = _aged(store)
    with caplog.at_level(logging.INFO, logger="api.middleware.session"):
        _send(store, sid)
    (record,) = [r for r in caplog.records if r.name == "api.middleware.session"]
    line = record.getMessage()
    assert record.levelno == logging.INFO
    assert line == "host_profile_session_held: outcome=refuse method=GET path=/probe"
    for private in ("u-gated", GATED["email"], sid[:8]):
        assert private not in line


# --- the record ---------------------------------------------------------------------------------


def test_a_flat_record_is_not_rewritten_while_held(monkeypatch, store):
    redis = store[1]
    flat = json.dumps(dict(GATED))
    redis.fake.setex("session:flat-1", AGED_TTL, flat)
    _decide(monkeypatch, "refuse")
    assert _send(store, "flat-1") == _held("refused")
    assert redis.fake.get("session:flat-1") == flat
    assert redis.fake.ttl("session:flat-1") <= AGED_TTL
    assert not redis.fake.exists("user_sessions:u-gated")

    _decide(monkeypatch, "allow")
    assert _send(store, "flat-1") == ADMITTED
    assert is_container(json.loads(redis.fake.get("session:flat-1")))
    assert _is_renewed(redis, "flat-1")


def test_a_session_deleted_during_the_decision_is_not_brought_back(monkeypatch, store):
    sid = _aged(store)

    async def _delete_then_allow(_identity, *, host_profile: str) -> str:
        store[0].delete_session(sid)
        return "allow"

    monkeypatch.setattr("api.middleware.session.request_profile_access", _delete_then_allow)
    _send(store, sid)
    assert store[1].fake.keys("*") == []


# --- through the application -----------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
def test_logout_ends_a_held_session(monkeypatch, stack, outcome):  # noqa: F811
    client, sessions = stack
    set_policy(monkeypatch, "off")
    client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    full = client.post("/api/v1/auth/logout")

    use_profiles(monkeypatch, LISTED)
    _decide(monkeypatch, outcome)
    sid = sessions.create_session(GATED, amr="pwd")
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    held = client.post("/api/v1/auth/logout")
    assert (held.status_code, held.json()) == (full.status_code, full.json())
    assert held.status_code == 200
    assert sessions.get_session(sid, update_access=False) is None


@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
def test_the_readers_behind_the_request_user_see_none(monkeypatch, stack, outcome):  # noqa: F811
    client, sessions = stack
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, LISTED)
    _decide(monkeypatch, outcome)
    client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))

    seen: list[Any] = []
    real = oidc_routes._browser

    def _recording(request):
        seen.append(real(request))
        return seen[-1]

    monkeypatch.setattr(oidc_routes, "_browser", _recording)
    client.get("/oidc/authorize")
    assert seen and seen[0] is None

    consent = client.get(
        "/api/v1/oauth/authorize?" + QUERIES[("GET", "/api/v1/oauth/authorize")],
        follow_redirects=False,
    )
    assert consent.status_code == 307
    assert "/login?return_to=" in consent.headers["location"]


def test_an_unreadable_decision_is_answered_inside_cors(monkeypatch, stack):  # noqa: F811
    _client, sessions = stack
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, LISTED)
    _decide(monkeypatch, "unavailable")
    origin = config_settings.get_settings().cors_origins_list[0]
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    response = client.get("/api/v1/agents", headers={"Origin": origin})
    assert _answer(response) == (503, "AUTH-304")
    assert response.headers.get("access-control-allow-origin") == origin


@pytest.mark.parametrize(
    ("method", "path", "decisions"),
    [("GET", "/api/v1/agents", 1), ("POST", "/mcp", 1), ("GET", "/api/v1/auth/config", 0)],
)
def test_how_often_one_request_is_decided(
    monkeypatch,
    stack,  # noqa: F811
    caplog,
    method,
    path,
    decisions,
):
    """Once on the REST API and on the MCP endpoint, whose own cookie sign-in takes
    the outcome of the middleware in front of it; never on a public path.
    ``docs/deployment.md`` tells the operator what a listed entry costs."""
    client, sessions = stack
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, LISTED)
    recorder = _decide(monkeypatch, "refuse")
    client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    with caplog.at_level(logging.INFO):
        client.request(method, path, json={} if method == "POST" else None)
    assert recorder.calls == ONE_DECISION * decisions
    held = [r for r in caplog.records if r.getMessage().startswith("host_profile_session_held:")]
    assert len(held) == decisions


# --- the pins -------------------------------------------------------------------------------------------


def test_the_middleware_readers_state_their_access_treatment():
    middleware = ("api/middleware/session.py", "SessionMiddleware.dispatch")
    assert ACCESS_TREATMENT[(*middleware, "get_session")] == DECIDES
    assert ACCESS_TREATMENT[(*middleware, "renew_session")] == BEHIND_REQUEST_DECISION
