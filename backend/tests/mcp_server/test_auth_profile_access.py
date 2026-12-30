"""The host profile access decision on the MCP endpoint's cookie path (#3390).

While a host profile is listed, the session cookie is a credential only when
the active account may use the profile of the request. Any other answer is "no
credential": there is no exception, and the session is neither renewed nor
rewritten (one corner is renewed, see
``test_an_account_that_became_active_in_between_is_decided``). With no profile
listed the decision is not asked.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.session_grant import RequestAccess
from mcp_server.auth import (
    MissingCredentialsError,
    _verify_session_cookie,
    authenticate_mcp_request,
)
from tests.api.test_session_mfa_gate import (
    GATED,
    RENEWAL_TTL,
    RecordingRedis,
    _age,
    _full_verdict,
    _is_renewed,
    _renewing_read,
    _verdict,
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
from tests.auth.session_store_pins.treatments import (
    BEHIND_REQUEST_DECISION,
    CONSTRUCTION,
    DECIDES,
    NOT_YET,
)

Store = tuple[SessionManager, RecordingRedis]

ONE_DECISION = [("u-gated", "default")]


@pytest.fixture
def store(monkeypatch) -> Store:
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    use_profiles(monkeypatch, LISTED)
    return recording_store(monkeypatch, RENEWAL_TTL)


def _decide(monkeypatch, outcome: str) -> AccessRecorder:
    return use_access(monkeypatch, {("u-gated", "default"): outcome}, default="allow")


def _aged(store: Store, profile: str = "default") -> tuple[str, bytes]:
    sessions, redis = store
    sid = sessions.create_session(GATED, amr="pwd", host_profile=profile)
    _age(redis, sid)
    return sid, f"{SESSION_COOKIE_NAME}={sid}".encode()


@pytest.mark.asyncio
async def test_an_allowed_session_is_a_credential_and_renewed_once(monkeypatch, store):
    recorder = _decide(monkeypatch, "allow")
    sid, cookie = _aged(store)
    assert await _verify_session_cookie(cookie) == "u-gated"
    assert store[1].commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(store[1], sid)
    assert recorder.calls == ONE_DECISION


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refuse", "start", "unavailable", "something new"])
async def test_any_other_outcome_is_no_credential(monkeypatch, store, outcome):
    recorder = _decide(monkeypatch, outcome)
    sid, cookie = _aged(store)
    before = store[1].fake.get(f"session:{sid}")
    assert await _verify_session_cookie(cookie) is None
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)
    assert before is not None and store[1].fake.get(f"session:{sid}") == before
    assert recorder.calls == ONE_DECISION


@pytest.mark.asyncio
async def test_a_held_session_is_not_judged_by_the_sign_in_policy(monkeypatch, store):
    set_policy(monkeypatch, "all")
    policy_db = patch_state(monkeypatch, IN_SCOPE_NO_FACTOR)
    _decide(monkeypatch, "refuse")
    _sid, cookie = _aged(store)
    assert await _verify_session_cookie(cookie) is None
    assert policy_db.opened == 0


@pytest.mark.asyncio
async def test_an_allowed_session_is_still_judged_by_the_sign_in_policy(monkeypatch, store):
    _decide(monkeypatch, "allow")
    sid, cookie = _aged(store)
    _verdict(monkeypatch, "reauth")
    assert await _verify_session_cookie(cookie) is None
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)

    _full_verdict(monkeypatch)
    store[1].commands.clear()
    assert await _verify_session_cookie(cookie) == "u-gated"
    assert store[1].commands == [("get", f"session:{sid}"), *_renewing_read(sid)]


@pytest.mark.asyncio
async def test_a_decision_that_raises_is_no_credential(monkeypatch, store):
    decision = AsyncMock(side_effect=RuntimeError("bug"))
    monkeypatch.setattr("auth.session_grant.request_profile_access", decision)
    sid, cookie = _aged(store)
    assert await _verify_session_cookie(cookie) is None
    decision.assert_awaited_once()
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)


@pytest.mark.asyncio
async def test_the_decision_uses_the_profile_the_transport_passed(monkeypatch, store):
    use_profiles(monkeypatch, SECOND)
    recorder = use_access(monkeypatch, {("u-gated", "second"): "allow"})
    sid, cookie = _aged(store, "second")
    assert await _verify_session_cookie(cookie, host_profile="second") == "u-gated"
    assert _is_renewed(store[1], sid)
    assert recorder.calls == [("u-gated", "second")]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["default", "second"])
async def test_without_a_profile_the_decision_is_not_asked(monkeypatch, store, profile):
    use_profiles(monkeypatch)
    decision = AsyncMock(side_effect=AssertionError("no decision expected"))
    monkeypatch.setattr("auth.session_grant.request_profile_access", decision)
    sid, cookie = _aged(store, profile)
    assert await _verify_session_cookie(cookie, host_profile=profile) == "u-gated"
    assert store[1].commands == _renewing_read(sid)
    decision.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_held_cookie_is_missing_credentials(monkeypatch, store):
    _decide(monkeypatch, "refuse")
    _sid, cookie = _aged(store)
    with pytest.raises(MissingCredentialsError):
        await authenticate_mcp_request(None, cookie_header=cookie)


@pytest.mark.asyncio
async def test_a_held_session_is_logged_once(monkeypatch, store, caplog):
    _decide(monkeypatch, "refuse")
    sid, cookie = _aged(store)
    with caplog.at_level(logging.INFO, logger="mcp_server.auth"):
        assert await _verify_session_cookie(cookie) is None
    (record,) = [r for r in caplog.records if r.name == "mcp_server.auth"]
    line = record.getMessage()
    assert record.levelno == logging.INFO
    assert line == "host_profile_session_held: outcome=refuse surface=mcp"
    for private in ("u-gated", GATED["email"], sid[:8]):
        assert private not in line


# --- the outcome the session middleware kept on the request -------------------------------


@pytest.mark.asyncio
async def test_the_middlewares_allow_is_taken_and_the_session_read_once(monkeypatch, store):
    recorder = _decide(monkeypatch, "refuse")
    sid, cookie = _aged(store)
    access = RequestAccess(sid, "u-gated", "default", "allow")
    assert await _verify_session_cookie(cookie, profile_access=access) == "u-gated"
    assert store[1].commands == _renewing_read(sid)
    assert recorder.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refuse", "start", "unavailable", "something new"])
async def test_the_middlewares_other_outcomes_are_no_credential(
    monkeypatch, store, caplog, outcome
):
    recorder = _decide(monkeypatch, "allow")
    sid, cookie = _aged(store)
    access = RequestAccess(sid, "u-gated", "default", outcome)
    with caplog.at_level(logging.INFO, logger="mcp_server.auth"):
        assert await _verify_session_cookie(cookie, profile_access=access) is None
    assert store[1].commands == []
    assert not _is_renewed(store[1], sid)
    assert recorder.calls == []
    # The middleware wrote the line.
    assert "host_profile_session_held" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("session", "profile"), [("another-session", "default"), (None, "second")])
async def test_an_outcome_for_something_else_is_not_taken(monkeypatch, store, session, profile):
    """Another session or another host profile: decided here, before any renewal."""
    recorder = _decide(monkeypatch, "refuse")
    sid, cookie = _aged(store)
    access = RequestAccess(session or sid, "u-gated", profile, "allow")
    assert await _verify_session_cookie(cookie, profile_access=access) is None
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)
    assert recorder.calls == ONE_DECISION


@pytest.mark.asyncio
async def test_an_account_that_became_active_in_between_is_decided(monkeypatch, store):
    """Refused. This is the one refusal after a renewing read: the middleware admitted
    and renewed the same session just before, and making another account active
    writes the record with its full lifetime anyway."""
    recorder = _decide(monkeypatch, "refuse")
    sid, cookie = _aged(store)
    access = RequestAccess(sid, "u-other", "default", "allow")
    assert await _verify_session_cookie(cookie, profile_access=access) is None
    assert store[1].commands == _renewing_read(sid)
    assert recorder.calls == ONE_DECISION


@pytest.mark.asyncio
async def test_the_middlewares_allow_is_still_judged_by_the_sign_in_policy(monkeypatch, store):
    _decide(monkeypatch, "allow")
    sid, cookie = _aged(store)
    access = RequestAccess(sid, "u-gated", "default", "allow")
    _verdict(monkeypatch, "reauth")
    assert await _verify_session_cookie(cookie, profile_access=access) is None
    assert store[1].commands == [("get", f"session:{sid}")]
    assert not _is_renewed(store[1], sid)


def test_the_request_readers_state_their_access_treatment():
    middleware = ("api/middleware/session.py", "SessionMiddleware.dispatch")
    reader = ("mcp_server/auth.py", "_verify_session_cookie")
    assert ACCESS_TREATMENT == {
        (*middleware, "get_session"): DECIDES,
        (*middleware, "renew_session"): BEHIND_REQUEST_DECISION,
        (*reader, CONSTRUCTION): DECIDES,
        (*reader, "get_session"): DECIDES,
        (*reader, "renew_session"): BEHIND_REQUEST_DECISION,
    }
    assert NOT_YET not in ACCESS_TREATMENT.values()
