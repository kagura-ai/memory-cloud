"""A sign-out ends only a session of the request's host profile (#3402).

A cookie that names a session of another profile gets the answer and the
cleared cookie of a session that is already gone, and the record stays as it
is. What the store does is in ``tests/auth/test_session_host_profile.py``.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import Response

from api.routes import auth as auth_routes
from auth.profile_account_id import profile_account_id
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from services.profile_start import PROFILE_START_COOKIE, PROFILE_START_PATH
from tests.api._profile_requests import SECOND_HOST, profile_request
from tests.api.test_profile_session_route_pins import (
    CASES,
    EXPECTED,
    LOGOUT,
    bind_store,
    run_case,
)
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    OTHER,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_access, use_profiles
from tests.auth._mfa_policy import set_policy

APP = "app.example.com"
SECOND_NAME = "second.example.org"
THIRD_NAME = "third.example.net"
WRITES = {"delete", "set", "setex", "expire", "sadd", "srem"}


class Visitor:
    """Sends a sign-out with the cookie of an aged session of two accounts or one."""

    def __init__(self, monkeypatch, client: Any) -> None:
        self.client = client
        self.manager, self.recorder = bind_store(monkeypatch)

    def session(self, profile: str, *accounts: dict[str, Any]) -> str:
        sid = self.manager.create_session(accounts[0], amr="pwd", host_profile=profile)
        for account in accounts[1:]:
            assert self.manager.add_account(sid, account, amr="pwd")
        for key in self.recorder.fake.keys("*"):
            self.recorder.fake.expire(key, AGED_TTL)
        self.recorder.commands.clear()
        return sid

    def sign_out(self, host: str, sid: str, scope: str) -> Any:
        self.client.cookies.clear()
        self.client.cookies.set(SESSION_COOKIE_NAME, sid)
        return self.client.post(f"{LOGOUT}?scope={scope}", headers={"host": host})

    def stored(self) -> dict[str, tuple[Any, int]]:
        """Every key of the store with its value and its lifetime."""
        fake = self.recorder.fake
        return {
            key: (
                fake.smembers(key) if key.startswith("user_sessions:") else fake.get(key),
                fake.ttl(key),
            )
            for key in fake.keys("*")
        }


@pytest.fixture
def visitor(monkeypatch, stack) -> Visitor:  # noqa: F811
    client, _sessions = stack
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND, THIRD)
    use_access(monkeypatch, default="allow")
    return Visitor(monkeypatch, client)


def _ended(scope: str) -> dict[str, Any]:
    return {
        "success": True,
        "scope": scope,
        "session_ended": True,
        "message": "Logged out successfully",
    }


def _assert_cleared(response: Any) -> None:
    header = response.headers.get_list("set-cookie")[-1]
    assert header.startswith(f'{SESSION_COOKIE_NAME}=""') and "Max-Age=0" in header


@pytest.mark.parametrize("scope", ["all", "current"])
def test_a_session_of_the_requests_profile_is_ended(visitor, scope):
    sid = visitor.session("second", GATED)

    response = visitor.sign_out(SECOND_NAME, sid, scope)

    assert (response.status_code, response.json()) == (200, _ended(scope))
    _assert_cleared(response)
    assert visitor.stored() == {}


@pytest.mark.parametrize("scope", ["all", "current"])
@pytest.mark.parametrize(
    ("host", "profile"),
    [(APP, "second"), (SECOND_NAME, "default"), (THIRD_NAME, "second")],
)
def test_a_session_of_another_profile_stays_as_it_is(visitor, host, profile, scope):
    sid = visitor.session(profile, OTHER, GATED)
    before = visitor.stored()
    assert len(before) == 3

    response = visitor.sign_out(host, sid, scope)

    # What the answer of a session that is already gone is.
    assert (response.status_code, response.json()) == (200, _ended(scope))
    _assert_cleared(response)
    assert not {command for command, _key in visitor.recorder.commands} & WRITES
    assert visitor.stored() == before


def _set_names(response: Any) -> list[str]:
    return [header.split("=", 1)[0] for header in response.headers.get_list("set-cookie")]


@pytest.mark.parametrize("scope", ["all", "current"])
def test_a_sign_out_of_an_additional_profile_removes_a_pending_start(visitor, scope):
    """With a session, with one that another account keeps, and without one."""
    one = visitor.sign_out(SECOND_NAME, visitor.session("second", GATED), scope)
    two = visitor.sign_out(SECOND_NAME, visitor.session("second", OTHER, GATED), scope)
    visitor.client.cookies.clear()
    none = visitor.client.post(f"{LOGOUT}?scope={scope}", headers={"host": SECOND_NAME})

    assert _set_names(none) == [PROFILE_START_COOKIE]
    assert _set_names(one) == [PROFILE_START_COOKIE, SESSION_COOKIE_NAME]
    kept = scope == "current"
    assert _set_names(two) == [PROFILE_START_COOKIE, *([] if kept else [SESSION_COOKIE_NAME])]
    for response in (one, two, none):
        header = response.headers.get_list("set-cookie")[0]
        assert "Max-Age=0" in header and f"Path={PROFILE_START_PATH}" in header


def test_a_sign_out_of_the_default_profile_sets_the_session_cookie_only(visitor):
    response = visitor.sign_out(APP, visitor.session("default", GATED), "all")
    assert _set_names(response) == [SESSION_COOKIE_NAME]


def test_the_default_profile_answers_the_account_id_that_remains(visitor):
    sid = visitor.session("default", OTHER, GATED)
    response = visitor.sign_out(APP, sid, "current")
    assert response.json()["active_user_id"] == "u-other"
    assert "set-cookie" not in response.headers


@pytest.mark.asyncio
async def test_an_additional_profile_answers_an_opaque_id_for_the_one_that_remains(visitor):
    sid = visitor.session("second", OTHER, GATED)

    answer = await auth_routes.logout(
        profile_request(SECOND_HOST, cookies={SESSION_COOKIE_NAME: sid}),
        Response(),
        scope="current",
    )

    assert answer["session_ended"] is False
    assert answer["active_user_id"] == profile_account_id("second", "u-other")


@pytest.mark.parametrize(
    "name", [name for name, case in CASES.items() if case.path.startswith(LOGOUT)]
)
def test_a_listed_profile_adds_the_unrenewed_read_and_nothing_else(
    monkeypatch,
    stack,  # noqa: F811
    name,
):
    """The read a listed entry already costs every request with a live session."""
    client, _sessions = stack
    use_profiles(monkeypatch, LISTED)
    use_access(monkeypatch, default="allow")

    expected = EXPECTED[name]
    live = ("expire", "session:SID") in expected.commands or name == "sign-out of a flat record"
    extra = [("get", "session:SID")] if live else []
    assert run_case(monkeypatch, client, name) == expected._replace(
        commands=[*extra, *expected.commands]
    )
