"""The way out of a session held for its host profile, through the application (#3389, #3390).

Two decisions meet here. The session middleware asks once per request whether
the active account may use the host profile, and holds a session that may not;
the account list and the account switch are reached all the same. The switch
asks for the account it would activate. So a browser whose active account is
refused lists its accounts, switches to one that may use the profile, and is
admitted again.

The walk runs for a session of the default profile while an entry is listed.
On an additional profile the account switch is outside the routes a web
session reaches (#3402); the last test states what such a session meets there.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
import config.settings as config_settings
from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME
from config.host_profiles import HostProfile
from tests.api._profile_requests import SECOND_HOST
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    OTHER,
    RENEWAL_TTL,
    _answer,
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
from tests.auth._mfa_policy import set_policy

ME = "/api/v1/auth/me"
LIST = "/api/v1/auth/accounts"
SWITCH = "/api/v1/auth/accounts/switch"

#: Signed in on the browser as well, and refused like the active account.
ALSO_REFUSED = {
    "sub": "u-also-refused",
    "user_id": "u-also-refused",
    "email": "also-refused@example.test",
    "name": "Also Refused",
    "role": "user",
}

REFUSED = (403, "AUTH-315")
UNAVAILABLE = (503, "AUTH-304")


class Browser:
    """A browser signed in to three accounts; ``u-gated`` is active, ``u-other`` may
    use the profile. The lifetime of the session is aged before each request, so a
    renewal shows."""

    def __init__(
        self, monkeypatch: Any, client: TestClient, entry: HostProfile, profile: str, host: bytes
    ) -> None:
        self.client = client
        self.profile = profile
        self.host = host.decode()
        set_policy(monkeypatch, "off")
        # The custom-domain guard would answer the hosts of these tests itself.
        settings = config_settings.get_settings()
        monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)
        use_profiles(monkeypatch, entry)
        self.manager, self.redis = recording_store(monkeypatch, RENEWAL_TTL)
        monkeypatch.setattr(api_main, "_session_middleware_manager", self.manager)
        monkeypatch.setattr(auth_routes, "_session_manager", self.manager)
        self.sid = self.manager.create_session(OTHER, amr="oauth", host_profile=profile)
        for account in (ALSO_REFUSED, GATED):
            assert self.manager.add_account(self.sid, account, amr="pwd", expected_profile=profile)
        self.access: AccessRecorder = use_access(monkeypatch, {("u-other", profile): "allow"})

    def send(self, method: str, path: str, *, cookie: bool = True, **kwargs: Any) -> Any:
        self.client.cookies.clear()
        if cookie:
            self.client.cookies.set(SESSION_COOKIE_NAME, self.sid)
        self.access.calls.clear()
        self.redis.fake.expire(f"session:{self.sid}", AGED_TTL)
        return self.client.request(method, path, headers={"host": self.host}, **kwargs)

    def switch(self, target: str) -> Any:
        return self.send("POST", SWITCH, json={"user_id": target})

    @property
    def decided(self) -> list[str | None]:
        """The accounts the last request decided, in order, all on this profile."""
        assert {profile for _account, profile in self.access.calls} <= {self.profile}
        return [account for account, _profile in self.access.calls]

    @property
    def record(self) -> str | None:
        return self.redis.fake.get(f"session:{self.sid}")

    @property
    def active(self) -> str:
        return json.loads(self.record or "{}")["active"]

    @property
    def renewed(self) -> bool:
        return self.redis.fake.ttl(f"session:{self.sid}") > AGED_TTL


@pytest.fixture(
    params=[(LISTED, "default", b"app.example.com")],
    ids=["default"],
)
def signed_in(request, monkeypatch, stack) -> Browser:  # noqa: F811
    client, _sessions = stack
    return Browser(monkeypatch, client, *request.param)


def test_a_held_session_lists_switches_and_is_admitted(signed_in):
    before = signed_in.record

    # Held: the answer of a request without a session, and no renewal.
    anonymous = signed_in.send("GET", ME, cookie=False)
    assert signed_in.decided == []
    held = signed_in.send("GET", ME)
    assert held.status_code == 401
    assert _answer(held) == _answer(anonymous)
    assert signed_in.decided == ["u-gated"]
    assert not signed_in.renewed and signed_in.record == before

    # The account list answers. Only the active account is decided, and the
    # request does not renew the session.
    listed = signed_in.send("GET", LIST)
    assert listed.status_code == 200
    assert {a["user_id"]: a["is_active"] for a in listed.json()["accounts"]} == {
        "u-other": False,
        "u-also-refused": False,
        "u-gated": True,
    }
    assert signed_in.decided == ["u-gated"]
    assert not signed_in.renewed and signed_in.record == before

    # The switch is reached, decides the account it activates, and activates it.
    switched = signed_in.switch("u-other")
    assert (switched.status_code, switched.json()) == (
        200,
        {"success": True, "active_user_id": "u-other"},
    )
    assert signed_in.decided == ["u-gated", "u-other"]
    assert signed_in.active == "u-other"

    # Admitted, as the account switched to, and renewed.
    admitted = signed_in.send("GET", ME)
    assert admitted.status_code == 200
    assert admitted.json()["user"]["id"] == "u-other"
    assert signed_in.decided == ["u-other"]
    assert signed_in.renewed


def test_a_held_session_does_not_switch_to_an_account_that_is_refused(signed_in):
    before = signed_in.record
    assert _answer(signed_in.switch("u-also-refused")) == REFUSED
    assert signed_in.decided == ["u-gated", "u-also-refused"]
    assert signed_in.record == before
    assert signed_in.send("GET", ME).status_code == 401


def test_a_held_session_learns_nothing_about_an_account_outside_it(signed_in):
    before = signed_in.record
    refused = signed_in.switch("u-stranger")
    assert refused.status_code == 404
    # The active account's own decision; the stranger is not decided.
    assert signed_in.decided == ["u-gated"]
    assert signed_in.record == before


def test_an_admitted_session_does_not_switch_into_a_held_one(signed_in):
    assert signed_in.switch("u-other").status_code == 200
    assert _answer(signed_in.switch("u-gated")) == REFUSED
    assert signed_in.decided == ["u-other", "u-gated"]
    assert signed_in.active == "u-other"
    assert signed_in.send("GET", ME).status_code == 200


@pytest.mark.parametrize(("method", "path"), [("GET", LIST), ("POST", SWITCH)])
def test_an_unreadable_decision_holds_both_routes(monkeypatch, signed_in, method, path):
    signed_in.access = use_access(monkeypatch, default="unavailable")
    before = signed_in.record
    body = {"json": {"user_id": "u-other"}} if method == "POST" else {}
    assert _answer(signed_in.send(method, path, **body)) == UNAVAILABLE
    assert signed_in.decided == ["u-gated"]
    assert not signed_in.renewed and signed_in.record == before


def test_an_unreadable_target_is_not_switched_to(monkeypatch, signed_in):
    signed_in.access = use_access(monkeypatch, {("u-other", signed_in.profile): "unavailable"})
    before = signed_in.record
    assert _answer(signed_in.switch("u-other")) == UNAVAILABLE
    assert signed_in.decided == ["u-gated", "u-other"]
    assert signed_in.record == before


def test_on_an_additional_profile_the_switch_is_outside_the_scope(monkeypatch, stack):  # noqa: F811
    client, _sessions = stack
    browser = Browser(monkeypatch, client, SECOND, "second", SECOND_HOST)
    before = browser.record

    # The switch: the answer of a request without a cookie; nothing is read or decided.
    target = {"json": {"user_id": "u-other"}}
    anonymous = _answer(browser.send("POST", SWITCH, cookie=False, **target))
    assert _answer(browser.switch("u-other")) == anonymous
    assert browser.decided == []
    assert not browser.renewed and browser.record == before
    assert browser.active == "u-gated"

    # The identity route is inside the scope, and held as on the default profile.
    without_a_session = _answer(browser.send("GET", ME, cookie=False))
    held = browser.send("GET", ME)
    assert held.status_code == 401 and _answer(held) == without_a_session
    assert browser.decided == ["u-gated"]

    # So is the account list, which a held session reaches.
    listed = browser.send("GET", LIST)
    assert listed.status_code == 200
    assert sorted(a["is_active"] for a in listed.json()["accounts"]) == [False, False, True]
    assert browser.decided == ["u-gated"]
    assert not browser.renewed and browser.record == before
