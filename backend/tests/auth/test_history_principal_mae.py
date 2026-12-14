"""The history principal's access-event fields (#3165).

Authentication adapters set three more non-secret values on the per-request
``HistoryPrincipal``: the key's public prefix, a keyed session ref (never the
cookie) and the workspace the request is bound to. While access events for
people are off, no session ref is computed (no HMAC). The principal never
carries over from one request to the next.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from starlette.requests import Request

from auth.api_keys import VerifiedKey
from auth.history_principal import (
    HistoryPrincipal,
    get_history_principal,
    set_history_principal,
    set_history_scope_workspace,
)
from auth.session import SESSION_COOKIE_NAME
from auth.session_ref import SESSION_REF_LEN, session_ref_for

LEVEL = "services.memory_access_event_writer.people_level"
SESSION_ID = "browser-session-secret-0123456789"


@pytest.fixture(autouse=True)
def _clean_principal():
    set_history_principal()
    yield
    set_history_principal()


def _request(cookie: str | None = None) -> Request:
    headers = []
    if cookie is not None:
        headers.append((b"cookie", f"{SESSION_COOKIE_NAME}={cookie}".encode()))
    request = Request({"type": "http", "method": "GET", "path": "/api/v1/test", "headers": headers})
    request.state.user = {"user_id": "browser"}
    return request


def _key(workspace_id=None) -> VerifiedKey:
    return VerifiedKey(
        1,
        "owner",
        workspace_id,
        None,
        key_prefix="kagura_pref01",
        public_id="akey_" + "a" * 22,
    )


class TestSessionRef:
    def test_off_computes_nothing(self):
        hmac = MagicMock()
        with patch("utils.hashing.hmac_sha256_hex", new=hmac):
            assert session_ref_for(SESSION_ID) is None
        hmac.assert_not_called()

    def test_keyed_and_cut(self):
        with patch(LEVEL, return_value="denies"):
            ref = session_ref_for(SESSION_ID)
            assert ref is not None and len(ref) == SESSION_REF_LEN == 32
            assert SESSION_ID not in ref
            assert session_ref_for(SESSION_ID) == ref  # stable for joins
            assert session_ref_for(SESSION_ID + "x") != ref
            assert session_ref_for(None) is None
            assert session_ref_for("") is None


class TestPrincipal:
    def test_defaults(self):
        p = HistoryPrincipal()
        assert p.key_prefix is None and p.session_ref is None and p.scope_workspace_id is None

    def test_scope_setter_keeps_the_rest(self):
        ws = uuid4()
        set_history_principal("api_key", credential_id="c", key_prefix="kagura_x")
        set_history_scope_workspace(ws)
        p = get_history_principal()
        assert (p.kind, p.credential_id, p.key_prefix, p.scope_workspace_id) == (
            "api_key",
            "c",
            "kagura_x",
            ws,
        )

    @pytest.mark.asyncio
    async def test_a_new_request_task_starts_empty(self):
        async def first():
            set_history_principal("api_key", credential_id="c", scope_workspace_id=uuid4())

        async def second():
            return get_history_principal()

        await asyncio.create_task(first())
        assert await asyncio.create_task(second()) == HistoryPrincipal()


class TestRestAdapters:
    @pytest.mark.asyncio
    async def test_session_at_off_has_no_ref_and_no_hmac(self):
        from auth.dependencies import get_current_user

        hmac = MagicMock()
        with patch("utils.hashing.hmac_sha256_hex", new=hmac):
            await get_current_user(_request(SESSION_ID))
        p = get_history_principal()
        assert p.kind == "session" and p.session_ref is None
        hmac.assert_not_called()

    @pytest.mark.asyncio
    async def test_session_ref_when_people_are_recorded(self):
        from auth.dependencies import get_current_user

        with patch(LEVEL, return_value="all"):
            await get_current_user(_request(SESSION_ID))
            expected = session_ref_for(SESSION_ID)
        p = get_history_principal()
        assert p.session_ref == expected and p.session_ref is not None
        assert SESSION_ID not in repr(p)

    @pytest.mark.asyncio
    async def test_key_then_session_in_one_task_does_not_carry_over(self, monkeypatch):
        from auth.dependencies import get_current_user, get_user_from_api_key_or_session

        ws = uuid4()
        key = _key(ws)
        monkeypatch.setattr("auth.api_keys.APIKeyManager.verify_key", AsyncMock(return_value=key))
        await get_user_from_api_key_or_session(_request(), "kagura_test", AsyncMock())
        p = get_history_principal()
        assert p.kind == "api_key"
        assert p.credential_id == key.public_id
        assert p.key_prefix == "kagura_pref01"
        assert p.scope_workspace_id == ws

        await get_current_user(_request(SESSION_ID))
        p = get_history_principal()
        assert p == HistoryPrincipal("session")

    @pytest.mark.asyncio
    async def test_verify_api_key_user(self, monkeypatch):
        from auth.dependencies import verify_api_key_user

        ws = uuid4()
        monkeypatch.setattr(
            "auth.api_keys.APIKeyManager.verify_key", AsyncMock(return_value=_key(ws))
        )
        await verify_api_key_user(_request(), "kagura_test", AsyncMock())
        p = get_history_principal()
        assert (p.kind, p.key_prefix, p.scope_workspace_id) == ("api_key", "kagura_pref01", ws)

    @pytest.mark.asyncio
    async def test_global_key_has_no_scope(self, monkeypatch):
        from auth.dependencies import verify_api_key_user

        monkeypatch.setattr(
            "auth.api_keys.APIKeyManager.verify_key", AsyncMock(return_value=_key(None))
        )
        await verify_api_key_user(_request(), "kagura_test", AsyncMock())
        assert get_history_principal().scope_workspace_id is None

    @pytest.mark.asyncio
    async def test_standalone_verify_api_key_used_by_mcp(self, monkeypatch):
        from auth.dependencies import verify_api_key

        ws = uuid4()

        async def fake_get_db():
            yield AsyncMock()

        monkeypatch.setattr("db.base.get_db", fake_get_db)
        monkeypatch.setattr(
            "auth.api_keys.APIKeyManager.verify_key", AsyncMock(return_value=_key(ws))
        )
        assert await verify_api_key("kagura_test") is not None
        p = get_history_principal()
        assert (p.credential_id, p.key_prefix, p.scope_workspace_id) == (
            "akey_" + "a" * 22,
            "kagura_pref01",
            ws,
        )


class TestMcpAuth:
    COOKIE = f"{SESSION_COOKIE_NAME}={SESSION_ID}".encode()

    @pytest.mark.asyncio
    async def test_session_cookie_at_off(self):
        from mcp_server.auth import authenticate_mcp_request

        set_history_principal("api_key", credential_id="stale", scope_workspace_id=uuid4())
        hmac = MagicMock()
        with (
            patch("mcp_server.auth._verify_session_cookie", new=AsyncMock(return_value="u")),
            patch("utils.hashing.hmac_sha256_hex", new=hmac),
        ):
            await authenticate_mcp_request(None, cookie_header=self.COOKIE)
        assert get_history_principal() == HistoryPrincipal("session")
        hmac.assert_not_called()

    @pytest.mark.asyncio
    async def test_session_cookie_ref_when_people_are_recorded(self):
        from mcp_server.auth import authenticate_mcp_request

        with (
            patch("mcp_server.auth._verify_session_cookie", new=AsyncMock(return_value="u")),
            patch(LEVEL, return_value="denies"),
        ):
            await authenticate_mcp_request(None, cookie_header=self.COOKIE)
            expected = session_ref_for(SESSION_ID)
        assert get_history_principal().session_ref == expected
        assert expected is not None

    def test_cookie_id_parse(self):
        from mcp_server.auth import _mcp_session_ref, _session_cookie_id

        assert _session_cookie_id(self.COOKIE) == SESSION_ID
        assert _session_cookie_id(b"other=1") is None
        with patch(LEVEL, return_value="all"):
            # an unreadable header never fails the (already verified) request
            assert _mcp_session_ref(bytes([0x80, 0x81])) is None


class TestMcpTransportScope:
    """The stateless transport sets the bound workspace and resets per request."""

    @pytest.fixture
    def drive(self, monkeypatch):
        import mcp_server.tools as tools_mod
        from mcp_server import transport
        from mcp_server.tools import _workspace_binding
        from tests.mcp_server.test_transport_tool_profiles import (
            _modern_headers,
            _modern_request,
            _receive_for,
            _Recorder,
            _Sessions,
        )

        seen: list[HistoryPrincipal] = []
        state = SimpleNamespace(key_ws=None, default_ws=None, user_ws=uuid4())

        async def fake_auth(**_kwargs):
            # The real adapters reset, then set the verified principal.
            set_history_principal("api_key", credential_id="akey_x")
            return "user-1", None, state.key_ws

        async def fake_workspace(_user_id):
            return state.user_ws

        async def default_binding(*_args, **_kwargs):
            return state.default_ws

        async def fake_execute(**_kwargs):
            seen.append(get_history_principal())
            return [SimpleNamespace(type="text", text="ok")]

        monkeypatch.setattr(transport, "authenticate_mcp_request", fake_auth)
        monkeypatch.setattr(transport, "_get_user_workspace_id", fake_workspace)
        monkeypatch.setattr(transport, "get_session_manager", _Sessions)
        monkeypatch.setattr(_workspace_binding, "resolve_default_context_binding", default_binding)
        monkeypatch.setattr(tools_mod, "execute_tool_call", fake_execute)

        async def call():
            body = _modern_request("tools/call", name="get_usage", arguments={})
            send = _Recorder()
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/mcp/",
                "query_string": b"profile=core",
                "headers": list(_modern_headers(body).items()),
            }
            await transport.mcp_asgi_app(scope, _receive_for(body), send)
            assert send.status == 200
            return seen[-1]

        return state, call

    @pytest.mark.asyncio
    async def test_key_binding_sets_the_scope(self, drive):
        state, call = drive
        state.key_ws = uuid4()
        assert (await call()).scope_workspace_id == state.key_ws

    @pytest.mark.asyncio
    async def test_default_context_binding_sets_the_scope(self, drive):
        state, call = drive
        state.default_ws = uuid4()
        assert (await call()).scope_workspace_id == state.default_ws

    @pytest.mark.asyncio
    async def test_unbound_leaves_it_unset_and_nothing_carries_over(self, drive):
        state, call = drive
        state.key_ws = uuid4()
        assert (await call()).scope_workspace_id == state.key_ws
        state.key_ws = None
        principal = await call()
        assert principal.scope_workspace_id is None
        assert principal.credential_id == "akey_x"
