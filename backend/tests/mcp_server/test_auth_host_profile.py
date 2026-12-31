"""The MCP endpoint's cookie sign-in and the host profile (#3374).

A session cookie is a credential only on the host profile its session was
created under; otherwise it is none, and the session is not renewed.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

import mcp_server.transport as transport
from auth.session import SESSION_COOKIE_NAME, SessionManager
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
    _is_renewed,
    _renewing_read,
)
from tests.auth._host_profiles import SECOND, recording_store, use_profiles
from tests.auth._mfa_policy import patch_state, set_policy, state
from utils.exceptions import InvalidTokenError


@pytest.fixture
def store(monkeypatch) -> tuple[SessionManager, RecordingRedis]:
    set_policy(monkeypatch, "off")
    return recording_store(monkeypatch, RENEWAL_TTL)


def _aged(store, profile: str) -> tuple[str, bytes]:
    manager, recorder = store
    sid = manager.create_session(GATED, amr="pwd", host_profile=profile)
    _age(recorder, sid)
    return sid, f"{SESSION_COOKIE_NAME}={sid}".encode()


@pytest.mark.asyncio
async def test_the_default_reader_refuses_a_session_of_another_profile(store):
    _manager, recorder = store
    sid, cookie = _aged(store, "default")
    assert await _verify_session_cookie(cookie) == "u-gated"
    assert recorder.commands == _renewing_read(sid)

    sid, cookie = _aged(store, "second")
    before = recorder.fake.get(f"session:{sid}")
    assert await _verify_session_cookie(cookie) is None
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)
    assert before is not None and recorder.fake.get(f"session:{sid}") == before


@pytest.mark.asyncio
async def test_the_reader_of_another_profile(store):
    _manager, recorder = store
    sid, cookie = _aged(store, "default")
    assert await _verify_session_cookie(cookie, host_profile="second") is None
    assert not _is_renewed(recorder, sid)

    sid, cookie = _aged(store, "second")
    assert await _verify_session_cookie(cookie, host_profile="second") == "u-gated"
    assert _is_renewed(recorder, sid)


@pytest.mark.asyncio
async def test_the_two_step_read_compares_both_times(monkeypatch, store):
    _manager, recorder = store
    set_policy(monkeypatch, "all")
    fake_db = patch_state(monkeypatch, state(has_password=False))
    sid, cookie = _aged(store, "second")
    assert await _verify_session_cookie(cookie) is None
    assert recorder.commands == [("get", f"session:{sid}")]
    assert fake_db.opened == 0

    recorder.commands.clear()
    assert await _verify_session_cookie(cookie, host_profile="second") == "u-gated"
    assert recorder.commands == [("get", f"session:{sid}"), *_renewing_read(sid)]
    assert _is_renewed(recorder, sid)


@pytest.mark.asyncio
async def test_a_cookie_of_another_profile_is_no_credential(store):
    _sid, cookie = _aged(store, "default")
    with pytest.raises(MissingCredentialsError):
        await authenticate_mcp_request(None, cookie_header=cookie, host_profile="second")
    assert (await authenticate_mcp_request(None, cookie_header=cookie))[0] == "u-gated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profiles", "host", "expected"),
    [
        ((), b"app.example.com", "default"),
        ((), b"second.example.org", "default"),
        ((SECOND,), b"second.example.org", "second"),
        ((SECOND,), b"app.example.com", "default"),
    ],
)
async def test_the_transport_passes_the_requests_profile(monkeypatch, profiles, host, expected):
    if profiles:
        use_profiles(monkeypatch, *profiles)
    calls: list[dict[str, Any]] = []

    async def failing_auth(**kwargs):
        calls.append(kwargs)
        raise MissingCredentialsError("Missing Authorization header")

    monkeypatch.setattr(transport, "authenticate_mcp_request", failing_auth)
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp/",
        "query_string": b"",
        "headers": [(b"host", host)],
    }
    await transport.mcp_asgi_app(scope, receive, send)
    assert [call["host_profile"] for call in calls] == [expected]
    assert messages[0]["status"] == 401


# --------------------------- what is no credential on an additional profile (#3403)


@pytest.mark.asyncio
async def test_an_api_key_is_not_looked_up_on_an_additional_profile(monkeypatch):
    lookup = AsyncMock(return_value=("u-1", None, None))
    monkeypatch.setattr("mcp_server.auth._verify_api_key", lookup)
    with pytest.raises(InvalidTokenError) as refused:
        await authenticate_mcp_request("Bearer kagura_x", host_profile="second")
    assert refused.value.error_description == "Invalid or expired Bearer token"
    lookup.assert_not_awaited()

    assert await authenticate_mcp_request("Bearer kagura_x") == ("u-1", None, None)
    lookup.assert_awaited_once_with("kagura_x")


@pytest.mark.asyncio
async def test_a_cookie_is_not_read_on_an_additional_profile(monkeypatch):
    reader = AsyncMock(return_value="u-1")
    monkeypatch.setattr("mcp_server.auth._verify_session_cookie", reader)
    cookie = f"{SESSION_COOKIE_NAME}=sid-1".encode()
    with pytest.raises(MissingCredentialsError) as refused:
        await authenticate_mcp_request(None, cookie_header=cookie, host_profile="second")
    assert str(refused.value) == "Authorization header or session cookie required"
    reader.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_cookie_of_the_profile_itself_is_not_renewed_there(store):
    _manager, recorder = store
    sid, cookie = _aged(store, "second")
    before = recorder.fake.get(f"session:{sid}")
    assert before is not None
    recorder.commands.clear()
    with pytest.raises(MissingCredentialsError):
        await authenticate_mcp_request(None, cookie_header=cookie, host_profile="second")
    assert recorder.commands == []
    assert not _is_renewed(recorder, sid)
    assert recorder.fake.get(f"session:{sid}") == before
