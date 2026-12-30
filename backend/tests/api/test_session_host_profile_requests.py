"""A session is accepted only on the host profile it was created under (#3374).

The REST side: the session middleware, the add-account intent and the account
switch. A mismatch is "no session": one read, nothing renewed, nothing
deleted. The route probed on an additional profile is one of the route scope
(#3402): elsewhere the cookie is not read there.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME, SessionManager, is_container
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    OTHER,
    RENEWAL_TTL,
    RecordingRedis,
    _age,
    _is_renewed,
    _renewing_read,
    _replica,
)
from tests.auth._host_profiles import (
    SECOND,
    THIRD,
    http_scope,
    recording_store,
    use_access,
    use_profiles,
)
from tests.auth._mfa_policy import patch_state, set_policy, state

APP = "app.example.com"
#: A route a web session reaches on an additional profile (#3402).
IN_SCOPE = "/api/v1/auth/me"


@pytest.fixture
def store(monkeypatch) -> tuple[SessionManager, RecordingRedis]:
    set_policy(monkeypatch, "off")
    use_access(monkeypatch, default="allow")
    return recording_store(monkeypatch, RENEWAL_TTL)


def _aged(store, profile: str) -> str:
    manager, recorder = store
    sid = manager.create_session(GATED, amr="pwd", host_profile=profile)
    _age(recorder, sid)
    return sid


def _probe(store, sid: str, host: str, *, path: str = "/probe") -> dict[str, Any]:
    replica, seen = _replica(store[0])
    if path != "/probe":
        (probe,) = [r.endpoint for r in replica.routes if getattr(r, "path", None) == "/probe"]
        replica.add_api_route(path, probe, methods=["GET"])
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    assert client.get(path, headers={"host": host}).status_code == 200
    return seen[-1]


def _browser_request(sid: str, host: bytes) -> Request:
    cookie = f"{SESSION_COOKIE_NAME}={sid}".encode()
    return Request(http_scope(host, extra=[(b"cookie", cookie)]))


# --- the middleware ---------------------------------------------------------------


@pytest.mark.parametrize("host", ["testserver", "second.example.org"])
def test_without_profiles_any_host_gets_todays_handling(store, host):
    _manager, recorder = store
    sid = _aged(store, "default")
    assert _probe(store, sid, host)["user"]["user_id"] == "u-gated"
    assert recorder.commands == _renewing_read(sid)
    assert _is_renewed(recorder, sid)


@pytest.mark.parametrize(
    ("profile", "host"),
    [
        ("default", "second.example.org"),
        ("second", APP),
        ("second", "third.example.net"),
    ],
)
def test_a_session_of_another_profile_is_no_session(monkeypatch, store, profile, host):
    _manager, recorder = store
    use_profiles(monkeypatch, SECOND, THIRD)
    sid = _aged(store, profile)
    before = recorder.fake.get(f"session:{sid}")
    seen = _probe(store, sid, host, path=IN_SCOPE)
    assert seen["user"] == "unset" and seen["user_id"] is None
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)
    assert before is not None and recorder.fake.get(f"session:{sid}") == before


@pytest.mark.parametrize(
    ("profile", "host"),
    [
        ("second", "second.example.org"),
        ("second", "www.second.example.org"),
        ("default", APP),
    ],
)
def test_a_session_of_the_same_profile_is_admitted_and_renewed(monkeypatch, store, profile, host):
    _manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    sid = _aged(store, profile)
    assert _probe(store, sid, host, path=IN_SCOPE)["user"]["user_id"] == "u-gated"
    assert recorder.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(recorder, sid)


def test_a_mismatch_is_refused_before_the_sign_in_policy(monkeypatch, store):
    _manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    set_policy(monkeypatch, "all")
    fake_db = patch_state(monkeypatch, state(has_password=False))
    sid = _aged(store, "second")
    seen = _probe(store, sid, APP)
    assert seen["user"] == "unset" and seen["check"] is False
    assert fake_db.opened == 0
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)


def test_an_admitted_request_renews_under_the_policy(monkeypatch, store):
    _manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    set_policy(monkeypatch, "all")
    patch_state(monkeypatch, state(has_password=False))
    sid = _aged(store, "second")
    assert _probe(store, sid, "second.example.org", path=IN_SCOPE)["user"]["user_id"] == "u-gated"
    assert recorder.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(recorder, sid)


def test_a_flat_record_keeps_working_on_the_default_host(monkeypatch, store):
    _manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    flat = json.dumps(dict(GATED))
    recorder.fake.setex("session:flat-1", AGED_TTL, flat)

    assert _probe(store, "flat-1", "second.example.org", path=IN_SCOPE)["user"] == "unset"
    assert recorder.fake.get("session:flat-1") == flat
    assert recorder.fake.ttl("session:flat-1") <= AGED_TTL

    assert _probe(store, "flat-1", APP)["user"]["user_id"] == "u-gated"
    assert is_container(json.loads(recorder.fake.get("session:flat-1")))


# --- account add and switch -------------------------------------------------------


def test_the_add_account_intent_is_unusable_from_another_profile(monkeypatch, store):
    manager, recorder = store
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    use_profiles(monkeypatch, SECOND)
    sid = _aged(store, "second")
    before = recorder.fake.get(f"session:{sid}")

    auth_routes._remember_add_account_intent("st", sid)
    refused = auth_routes._take_add_account_intent("st", _browser_request(sid, APP.encode()))
    assert refused == ("unusable", None, None)
    assert recorder.fake.get(f"session:{sid}") == before
    assert not _is_renewed(recorder, sid)

    auth_routes._remember_add_account_intent("st", sid)
    taken = auth_routes._take_add_account_intent("st", _browser_request(sid, b"second.example.org"))
    assert taken[:2] == ("add", sid)


@pytest.mark.asyncio
async def test_switching_is_refused_from_another_profile(monkeypatch, store):
    from tests.auth._host_profiles import use_access

    use_access(monkeypatch, default="allow")
    manager, recorder = store
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    use_profiles(monkeypatch, SECOND)
    sid = manager.create_session(OTHER, amr="oauth", host_profile="second")
    assert manager.add_account(sid, GATED, amr="pwd", expected_profile="second")
    body = auth_routes.AccountSwitchRequest(user_id="u-other")

    with pytest.raises(HTTPException) as refused:
        await auth_routes.switch_active_account(
            body, _browser_request(sid, APP.encode()), user=dict(GATED)
        )
    assert refused.value.status_code == 404
    assert json.loads(recorder.fake.get(f"session:{sid}"))["active"] == "u-gated"

    answer = await auth_routes.switch_active_account(
        body, _browser_request(sid, b"second.example.org"), user=dict(GATED)
    )
    assert answer == {"success": True, "active_user_id": "u-other"}
    assert json.loads(recorder.fake.get(f"session:{sid}"))["active"] == "u-other"
