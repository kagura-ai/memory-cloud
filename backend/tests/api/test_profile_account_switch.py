"""Switching the active account of a session, with a host profile configured (#3389).

The target must be an account of this session (404 otherwise, before anything
is decided about it) and may use the request's host profile; a refusal leaves
the session as it was.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request, raised
from tests.api.test_session_mfa_gate import GATED, OTHER, RENEWAL_TTL, _age, _is_renewed
from tests.auth._host_profiles import SECOND, recording_store, use_access, use_profiles
from tests.auth._mfa_policy import set_policy
from utils.exceptions import HostProfileAccessRefusedError, HostProfileAccessUnavailableError


class Held:
    """A session holding ``u-other`` and, active, ``u-gated``; its TTL is aged."""

    def __init__(self, monkeypatch: Any, **created: str) -> None:
        self.manager, self.recorder = recording_store(monkeypatch, RENEWAL_TTL)
        monkeypatch.setattr(auth_routes, "_session_manager", self.manager)
        self.sid = self.manager.create_session(OTHER, amr="oauth", **created)
        assert self.manager.add_account(self.sid, GATED, amr="pwd")
        _age(self.recorder, self.sid)
        self.recorder.commands.clear()
        #: The request's database session; the recorder only notes it.
        self.db: Any = object()

    async def switch(self, target: str, host: bytes = DEFAULT_HOST) -> Any:
        return await auth_routes.switch_active_account(
            auth_routes.AccountSwitchRequest(user_id=target),
            profile_request(host, cookies={SESSION_COOKIE_NAME: self.sid}),
            user=dict(GATED),
            db=self.db,
        )

    @property
    def record(self) -> str:
        return self.recorder.fake.get(f"session:{self.sid}")

    @property
    def renewed(self) -> bool:
        return _is_renewed(self.recorder, self.sid)


@pytest.fixture(autouse=True)
def _configured(monkeypatch) -> None:
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["u-stranger", "subject-of-other"])
async def test_a_non_member_is_answered_before_any_decision(monkeypatch, target) -> None:
    access = use_access(monkeypatch)
    monkeypatch.setitem(OTHER, "sub", "subject-of-other")
    held = Held(monkeypatch)
    # The subject names the identity for a session read, not for a switch.
    assert held.manager.session_holds_user(held.sid, "subject-of-other")
    before = held.record

    with pytest.raises(HTTPException) as refused:
        await held.switch(target)

    assert raised(refused.value) == ("HTTPException", 404, "Account not found in this session")
    assert access.calls == []
    assert held.record == before


@pytest.mark.asyncio
async def test_the_target_is_decided_before_the_switch(monkeypatch) -> None:
    held = Held(monkeypatch)
    log = held.recorder.commands
    access = use_access(monkeypatch, {("u-other", "default"): "allow"}, log=log)

    answer = await held.switch("u-other")

    assert answer == {"success": True, "active_user_id": "u-other"}
    key = f"session:{held.sid}"
    assert log[:2] == [("get", key), ("access", "u-other", "default")]
    assert ("get", key) in log[2:]
    assert access.calls == [("u-other", "default")]
    # On the request's own database session: no second connection.
    assert access.sessions == [held.db]
    assert held.manager.get_session(held.sid)["user_id"] == "u-other"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error", "answer"),
    [
        ("refuse", HostProfileAccessRefusedError, (403, "AUTH-315")),
        ("start", HostProfileAccessRefusedError, (403, "AUTH-315")),
        ("unavailable", HostProfileAccessUnavailableError, (503, "AUTH-304")),
    ],
)
async def test_a_target_that_is_not_allowed_is_not_switched_to(
    monkeypatch, sign_in_sink, outcome, error, answer
) -> None:
    access = use_access(monkeypatch, default=outcome)
    held = Held(monkeypatch)
    before = held.record

    with pytest.raises(error) as refused:
        await held.switch("u-other")

    assert (refused.value.status_code, refused.value.error_code) == answer
    assert access.calls == [("u-other", "default")]
    assert held.record == before
    assert not held.renewed
    # A switch is not a sign-in: no record.
    assert sign_in_sink.rows == []


@pytest.mark.asyncio
async def test_a_member_of_a_session_of_another_profile_is_decided_then_not_found(
    monkeypatch,
) -> None:
    access = use_access(monkeypatch, default="allow")
    held = Held(monkeypatch, host_profile="second")
    before = held.record

    with pytest.raises(HTTPException) as refused:
        await held.switch("u-other")

    assert refused.value.status_code == 404
    assert access.calls == [("u-other", "default")]
    assert held.record == before

    await held.switch("u-other", SECOND_HOST)
    assert access.calls[-1] == ("u-other", "second")
    assert held.record != before
