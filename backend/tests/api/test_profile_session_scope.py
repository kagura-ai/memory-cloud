"""What the session middleware does outside and inside the route scope (#3402).

On an additional host profile the cookie is read on the routes of
``auth.profile_route_scope`` only. Everywhere else a request with a cookie
leaves the middleware as one without: no Redis command, no decision, no state.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import api.middleware.session as session_middleware
from api.middleware.session import SessionMiddleware
from auth.profile_route_scope import PROFILE_SESSION_ROUTES
from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.session_grant import handed_on_access
from tests.api._profile_connection_routes import CONNECTIONS
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    RENEWAL_TTL,
    RecordingRedis,
    _renewing_read,
)
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    THIRD,
    recording_store,
    use_access,
    use_profiles,
)
from tests.auth._mfa_policy import patch_state, set_policy, state

SECOND_NAME = "second.example.org"
GRANT_ID = "5f0c0f5e-7d2e-4b1a-9d0e-3c3f5b0f6a11"
ME = ("GET", "/api/v1/auth/me")
LIST = ("GET", "/api/v1/auth/accounts")
END_CONNECTION = ("DELETE", f"{CONNECTIONS}/{GRANT_ID}")
PROBE = ("GET", "/probe")
OUTSIDE = [
    PROBE,
    ("POST", "/api/v1/auth/accounts/switch"),
    ("GET", "/api/v1/memories"),
    ("GET", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/me"),
    # An id that is not in its canonical form.
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID.upper()}"),
    ("DELETE", f"{CONNECTIONS}/{GRANT_ID}0"),
]
#: What the probe sees of a request without a session.
NO_SESSION = {
    "user": "unset",
    "user_id": None,
    "mfa_gate": "unset",
    "mfa_check": False,
    "profile_gate": "unset",
    "handed_on": None,
}


class Probe:
    """``SessionMiddleware`` over a recording store and one probe behind it."""

    def __init__(self, monkeypatch) -> None:
        self.manager: SessionManager
        self.redis: RecordingRedis
        self.manager, self.redis = recording_store(monkeypatch, RENEWAL_TTL)
        self.seen: list[dict[str, Any]] = []
        app = FastAPI()

        async def _probe(request: Request) -> dict[str, Any]:
            user = getattr(request.state, "user", "unset")
            self.seen.append(
                {
                    "user": user["user_id"] if isinstance(user, dict) else user,
                    "user_id": getattr(request.state, "user_id", None),
                    "mfa_gate": getattr(request.state, "mfa_gate", "unset"),
                    "mfa_check": hasattr(request.state, "mfa_check"),
                    "profile_gate": getattr(request.state, "profile_gate", "unset"),
                    "handed_on": handed_on_access(request.scope),
                }
            )
            return {}

        for method, path in {*OUTSIDE, *PROFILE_SESSION_ROUTES, END_CONNECTION}:
            app.add_api_route(path, _probe, methods=[method])
        app.add_middleware(SessionMiddleware, session_manager=self.manager)
        self.client = TestClient(app)

    def session(self, host_profile: str = "second") -> str:
        """An aged session, so that a renewal shows."""
        sid = self.manager.create_session(GATED, amr="pwd", host_profile=host_profile)
        self.redis.fake.expire(f"session:{sid}", AGED_TTL)
        self.redis.commands.clear()
        return sid

    def send(self, route: tuple[str, str], sid: str | None, host: str = SECOND_NAME) -> dict:
        self.client.cookies.clear()
        if sid is not None:
            self.client.cookies.set(SESSION_COOKIE_NAME, sid)
        assert self.client.request(*route, headers={"host": host}).status_code == 200
        return self.seen[-1]

    def renewed(self, sid: str) -> bool:
        return self.redis.fake.ttl(f"session:{sid}") > AGED_TTL


@pytest.fixture
def probe(monkeypatch) -> Probe:
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND)
    return Probe(monkeypatch)


@pytest.fixture
def access(monkeypatch):
    return use_access(monkeypatch, default="allow")


@pytest.mark.parametrize("route", OUTSIDE)
def test_outside_the_scope_the_cookie_is_not_read(probe, access, route):
    sid = probe.session()
    before = probe.redis.fake.get(f"session:{sid}")

    seen = probe.send(route, sid)

    assert seen == NO_SESSION == probe.send(route, None)
    assert probe.redis.commands == []
    assert access.calls == []
    assert probe.redis.fake.get(f"session:{sid}") == before
    assert not probe.renewed(sid)


def test_outside_the_scope_the_sign_in_policy_is_not_asked(monkeypatch, probe, access):
    set_policy(monkeypatch, "all")
    fake_db = patch_state(monkeypatch, state(has_password=False))

    assert probe.send(PROBE, probe.session()) == NO_SESSION
    assert fake_db.opened == 0


def test_outside_the_scope_one_debug_line_and_no_held_line(probe, access, caplog):
    sid = probe.session()
    caplog.set_level(logging.DEBUG, logger="api.middleware.session")

    probe.send(PROBE, sid)

    lines = [r for r in caplog.records if r.name == "api.middleware.session"]
    assert [(r.levelname, r.getMessage()) for r in lines] == [
        ("DEBUG", "Session cookie not read outside the route scope: GET /probe")
    ]


@pytest.mark.parametrize("route", [*sorted(PROFILE_SESSION_ROUTES), END_CONNECTION])
def test_inside_the_scope_the_session_is_admitted_and_renewed(probe, access, route):
    sid = probe.session()

    seen = probe.send(route, sid)

    assert (seen["user"], seen["user_id"]) == ("u-gated", "u-gated")
    assert probe.redis.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert access.calls == [("u-gated", "second")]
    assert probe.renewed(sid)


@pytest.mark.parametrize(
    ("profile", "host"), [("default", SECOND_NAME), ("second", "third.example.net")]
)
def test_inside_the_scope_a_session_of_another_profile_is_no_session(
    monkeypatch, probe, access, profile, host
):
    use_profiles(monkeypatch, SECOND, THIRD)
    sid = probe.session(profile)

    assert probe.send(ME, sid, host) == NO_SESSION
    assert probe.redis.commands == [("get", f"session:{sid}")]
    assert access.calls == []
    assert not probe.renewed(sid)


def test_inside_the_scope_a_refused_account_is_held(monkeypatch, probe):
    use_access(monkeypatch, {("u-gated", "second"): "refuse"})
    sid = probe.session()

    identity = probe.send(ME, sid)
    assert (identity["user"], identity["profile_gate"]) == ("unset", "refused")
    assert not probe.renewed(sid)

    accounts = probe.send(LIST, sid)
    assert (accounts["user"], accounts["profile_gate"]) == ("u-gated", "unset")
    assert not probe.renewed(sid)


def test_the_default_host_is_not_scoped(probe, access):
    sid = probe.session("default")

    assert probe.send(PROBE, sid, "app.example.com")["user"] == "u-gated"
    assert probe.redis.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert probe.renewed(sid)


@pytest.mark.parametrize("host", ["testserver", SECOND_NAME])
@pytest.mark.parametrize("profiles", [(), (LISTED,)], ids=["empty", "listed"])
def test_without_an_enabled_profile_every_host_is_in_scope(
    monkeypatch, probe, access, profiles, host
):
    use_profiles(monkeypatch, *profiles)
    sid = probe.session("default")

    assert probe.send(PROBE, sid, host)["user"] == "u-gated"
    unrenewed = [("get", f"session:{sid}")] if profiles else []
    assert probe.redis.commands == [*unrenewed, *_renewing_read(sid)]


def test_the_profile_is_resolved_once_per_request(monkeypatch, probe, access):
    resolved: list[str] = []
    resolve = session_middleware.request_profile_id

    def _counting(scope: Any) -> str:
        resolved.append(resolve(scope))
        return resolved[-1]

    monkeypatch.setattr(session_middleware, "request_profile_id", _counting)
    sid = probe.session()

    probe.send(ME, sid)
    assert resolved == ["second"]
    probe.send(PROBE, sid)
    assert resolved == ["second", "second"]
    probe.send(PROBE, None)
    assert len(resolved) == 2
