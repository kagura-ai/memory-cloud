"""An API key is no credential on an additional host profile (#3402).

The three REST dependencies answer a key-shaped Bearer there as an unknown
key, without looking it up. What they do on the default profile is pinned in
``tests/api/test_profile_session_route_pins.py``; the same cases run here with
a profile listed, and with one enabled on the default host.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import api.main as api_main
import config.settings as config_settings
from api.routes import auth as auth_routes
from auth import dependencies
from auth.session import SESSION_COOKIE_NAME
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.api.test_profile_session_route_pins import (
    DEPENDENCY_CASES,
    EXPECTED_DEPENDENCIES,
    KEY,
    TOKEN,
    SeenByDependency,
    plain_request,
    run_dependency,
)
from tests.api.test_session_mfa_gate import (
    GATED,
    RENEWAL_TTL,
    _answer,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    no_access_read,
    recording_store,
    use_access,
    use_profiles,
)
from tests.auth._mfa_policy import set_policy

UNKNOWN_KEY = (401, "Invalid or expired API key")
KEY_REFUSED = SeenByDependency(
    outcome=UNKNOWN_KEY,
    lookups=[],
    rejected=[("api_key", KEY)],
    commits=0,
    events=[
        {
            "key_prefix": KEY[:16],
            "event": "invalid_api_key_attempt",
            "log_level": "warning",
        }
    ],
)
#: The cases whose key the lookup would accept (or never sees today).
WITH_A_KEY = ["key only, known key", "session only, key", "key or session, known key"]
SIGNED_IN = {"user_id": "u-1", "email": "u-1@example.test", "role": "user"}


@pytest.fixture
def second(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_in", [False, True], ids=["key alone", "key and session"])
@pytest.mark.parametrize("name", WITH_A_KEY)
async def test_a_key_is_answered_as_an_unknown_one_without_a_lookup(
    monkeypatch, second, name, signed_in
) -> None:
    request = profile_request(SECOND_HOST)
    if signed_in:
        request.state.user = dict(SIGNED_IN)
    assert await run_dependency(monkeypatch, name, request) == KEY_REFUSED


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["session only, token", "key or session, token"])
async def test_another_bearer_keeps_its_answer(monkeypatch, second, name) -> None:
    seen = await run_dependency(monkeypatch, name, profile_request(SECOND_HOST))

    expected = EXPECTED_DEPENDENCIES[name]
    events = [
        {**event, "path": "/"} if "path" in event else dict(event) for event in expected.events
    ]
    assert seen == expected._replace(events=events)


@pytest.mark.asyncio
async def test_the_bearer_check_is_told_the_profile(monkeypatch, second) -> None:
    verify = AsyncMock(return_value=None)
    monkeypatch.setattr(dependencies, "_record_rejected", AsyncMock())
    monkeypatch.setattr(dependencies, "verify_oauth_bearer_token", verify)
    db = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await dependencies.get_user_from_api_key_or_session(
            profile_request(SECOND_HOST), api_key=TOKEN, db=db
        )
    assert (refused.value.status_code, refused.value.detail) == (
        401,
        "Invalid or expired Bearer token",
    )
    verify.assert_awaited_once_with(TOKEN, db, host_profile="second")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "detail"),
    [
        ("verify_api_key_user", "API key required"),
        ("require_session_auth", "Not authenticated"),
        ("get_user_from_api_key_or_session", "Not authenticated"),
    ],
)
async def test_no_credential_is_answered_as_on_the_default_host(second, name, detail) -> None:
    answers = []
    for host in (DEFAULT_HOST, SECOND_HOST):
        with pytest.raises(HTTPException) as refused:
            await getattr(dependencies, name)(profile_request(host), api_key=None, db=AsyncMock())
        answers.append((refused.value.status_code, refused.value.detail))
    assert answers[0] == answers[1]
    assert answers[0][0] == 401 and detail in answers[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", DEPENDENCY_CASES)
@pytest.mark.parametrize("entry", [LISTED, SECOND], ids=["listed", "default host"])
async def test_the_default_profile_does_what_it_did(monkeypatch, name, entry) -> None:
    """With an entry listed, and on the default host while one is enabled."""
    use_profiles(monkeypatch, entry)
    entered = no_access_read(monkeypatch)
    request = profile_request(DEFAULT_HOST, path="/api/v1/probe")

    assert await run_dependency(monkeypatch, name, request) == EXPECTED_DEPENDENCIES[name]
    assert entered == []


def test_where_a_key_is_accepted(monkeypatch) -> None:
    use_profiles(monkeypatch)
    # No profile is enabled: the request is not looked at.
    untouched: Any = object()
    assert dependencies._api_keys_accepted(untouched)
    use_profiles(monkeypatch, LISTED)
    assert dependencies._api_keys_accepted(untouched)
    assert dependencies._api_keys_accepted(plain_request())

    use_profiles(monkeypatch, SECOND)
    assert dependencies._api_keys_accepted(profile_request(DEFAULT_HOST))
    assert not dependencies._api_keys_accepted(profile_request(SECOND_HOST))


def test_a_key_beside_a_session_is_refused_through_the_application(
    monkeypatch,
    stack,  # noqa: F811
) -> None:
    client, _sessions = stack
    monkeypatch.setattr(config_settings.get_settings(), "mcp_public_domains_enabled", False)
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND)
    use_access(monkeypatch, default="allow")
    sessions, _recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    monkeypatch.setattr(auth_routes, "_session_manager", sessions)
    client.cookies.set(
        SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd", host_profile="second")
    )
    host = {"host": SECOND_HOST.decode()}

    refused = client.get("/api/v1/auth/me", headers={**host, "Authorization": f"Bearer {KEY}"})

    assert _answer(refused) == (401, "HTTP-401")
    assert refused.json()["message"] == UNKNOWN_KEY[1]
    # The session alone is admitted there.
    assert client.get("/api/v1/auth/me", headers=host).status_code == 200
