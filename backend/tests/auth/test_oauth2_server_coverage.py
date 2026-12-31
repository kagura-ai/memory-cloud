"""Comprehensive coverage tests for ``auth.oauth2_server``.

The module is an Authlib OAuth2 authorization server adapted for FastAPI with
*synchronous* SQLAlchemy sessions (Authlib requires sync access). Because the
project's shared ``conftest.py`` only exposes an async ``db_session``, and the
production code reaches into ``request`` objects and the session purely through
attribute / duck-typed access, these tests follow the house pattern established
in ``tests/auth/test_device_code_grant.py``: drive the grant + query + save
functions with ``MagicMock`` sessions and lightweight stub request objects, and
assert against real (un-persisted) ORM model instances.

Covered surfaces:
  * ``query_client`` (found / not-found)
  * ``save_token`` (authorization-code path, refresh path, the audience the
    grant passes in, and the missing-user_id ``ValueError`` branch)
  * ``_generate_token_with_expiry`` (shape) via the grant ``generate_token``
    overrides
  * ``AuthorizationCodeGrant``: ``save_authorization_code`` (granted scope,
    PKCE + resource from the validated request, missing user_id error),
    ``query_authorization_code`` (found / not-found / expired),
    ``delete_authorization_code``, ``authenticate_user``
  * ``RefreshTokenGrant``: ``authenticate_refresh_token`` (active / inactive /
    not-found), ``authenticate_user``, ``revoke_old_credential``
  * ``OAuth2AuthorizationServer`` construction + ``_register_grants`` PKCE
    kill-switch (on / off) and the thin delegating wrapper methods +
    ``create_authorization_server`` factory.

Nothing here touches the network.
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import pytest  # noqa: E402
from authlib.oauth2.rfc6749.errors import AccessDeniedError  # noqa: E402
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload  # noqa: E402

from auth import oauth2_server as mod  # noqa: E402
from auth.oauth2_server import (  # noqa: E402
    _PG_LOCK_NOT_AVAILABLE,
    AuthorizationCodeGrant,
    DeviceAuthorizationGrant,
    OAuth2AuthorizationServer,
    OwnerLockTimeout,
    RefreshTokenGrant,
    TemporarilyUnavailableError,
    _generate_token_with_expiry,
    _OAuthUser,
    browser_session_is_live,
    create_authorization_server,
    query_client,
    save_token,
    share_lock_owner,
)
from auth.oauth_token_storage import hash_oauth_token  # noqa: E402
from models.auth import (  # noqa: E402
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    User,
)
from utils.datetime import utcnow  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_client(client_id: str = "oauth_test123", **overrides: Any) -> OAuth2Client:
    """Build an un-persisted OAuth2Client ORM instance for attribute access."""
    kwargs: dict[str, Any] = {
        "client_id": client_id,
        "client_secret_hash": "x" * 64,
        "client_name": "Test Client",
        "redirect_uris": ["https://example.com/cb"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "memory:read memory:write",
        "token_endpoint_auth_method": "client_secret_post",
    }
    kwargs.update(overrides)
    return OAuth2Client(**kwargs)


def _make_token(**overrides: Any) -> OAuth2Token:
    kwargs: dict[str, Any] = {
        "client_id": "oauth_test123",
        "user_id": "user-abc",
        "token_type": "Bearer",
        "access_token": "access-tok",
        "refresh_token": "refresh-tok",
        "scope": "memory:read",
        "expires_in": 3600,
        "issued_at": utcnow(),
    }
    kwargs.update(overrides)
    return OAuth2Token(**kwargs)


def _make_authz_code(**overrides: Any) -> OAuth2AuthorizationCode:
    kwargs: dict[str, Any] = {
        "code": "the-code-1234567890",
        "client_id": "oauth_test123",
        "user_id": "user-abc",
        "redirect_uri": "https://example.com/cb",
        "scope": "memory:read",
        "auth_time": utcnow(),
        "expires_at": utcnow() + timedelta(seconds=600),
    }
    kwargs.update(overrides)
    return OAuth2AuthorizationCode(**kwargs)


def _make_authz_grant() -> AuthorizationCodeGrant:
    grant = AuthorizationCodeGrant.__new__(AuthorizationCodeGrant)
    grant.server = MagicMock()
    grant.server.host_profile = "default"
    grant.server.db_session = MagicMock()
    grant.server.db_session.execute.return_value.scalar_one.return_value = "hashed"
    return grant


def _make_refresh_grant() -> RefreshTokenGrant:
    grant = RefreshTokenGrant.__new__(RefreshTokenGrant)
    grant.server = MagicMock()
    grant.server.host_profile = "default"
    grant.server.db_session = MagicMock()
    grant.server.db_session.execute.return_value.scalar_one.return_value = "hashed"
    return grant


def _make_device_grant() -> DeviceAuthorizationGrant:
    grant = DeviceAuthorizationGrant.__new__(DeviceAuthorizationGrant)
    grant.server = MagicMock()
    grant.server.host_profile = "default"
    grant.server.db_session = MagicMock()
    grant.server.db_session.execute.return_value.scalar_one.return_value = "hashed"
    # should_slow_down records the poll with an update that matches the row.
    grant.server.db_session.query().filter_by().update.return_value = 1
    return grant


def _make_device(**overrides: Any) -> OAuth2DeviceCode:
    kwargs: dict[str, Any] = {
        "device_code": "dev-code-abc",
        "user_code": "ABCD1234",
        "client_id": "oauth_test123",
        "user_id": None,
        "scope": "memory:read",
        "expires_at": utcnow() + timedelta(seconds=600),
        "last_polled_at": None,
        "denied_at": None,
        "authorized_at": None,
    }
    kwargs.update(overrides)
    return OAuth2DeviceCode(**kwargs)


# ===========================================================================
# query_client
# ===========================================================================


class TestQueryClient:
    """``query_client`` filters by client_id and returns first / None."""

    def test_returns_client_when_found(self) -> None:
        session = MagicMock()
        client = _make_client()
        session.query.return_value.filter_by.return_value.first.return_value = client

        result = query_client(session, "oauth_test123", host_profile="default")

        assert result is client
        session.query.return_value.filter_by.assert_called_once_with(client_id="oauth_test123")

    def test_returns_none_when_not_found(self) -> None:
        session = MagicMock()
        session.query.return_value.filter_by.return_value.first.return_value = None

        assert query_client(session, "nope", host_profile="default") is None


# ===========================================================================
# save_token
# ===========================================================================


class TestSaveToken:
    """Token persistence covers user_id resolution + RFC 8707 resource."""

    def test_saves_token_with_user_from_request_user(self) -> None:
        session = MagicMock()
        session.execute.return_value.scalar_one.return_value = "hashed"
        client = _make_client()
        # authorization_code path: request.user present, no credential/data.
        request = SimpleNamespace(client=client, user=SimpleNamespace(user_id="user-xyz"))
        token = {
            "token_type": "Bearer",
            "access_token": "at-123",
            "refresh_token": "rt-123",
            "scope": "memory:read",
            "expires_in": 1800,
        }

        save_token(token, request, session)

        added = session.add.call_args_list[0].args[0]
        assert isinstance(added, OAuth2Token)
        assert added.client_id == "oauth_test123"
        assert added.user_id == "user-xyz"
        assert added.access_token == hash_oauth_token("at-123")
        assert added.refresh_token == hash_oauth_token("rt-123")
        assert added.scope == "memory:read"
        assert added.expires_in == 1800
        assert added.resource is None
        assert added.revoked is False
        session.commit.assert_called_once()

    def test_user_id_from_credential_when_request_user_missing(self) -> None:
        session = MagicMock()
        session.execute.return_value.scalar_one.return_value = "hashed"
        client = _make_client()
        # No .user: the user comes from request.credential.
        credential = SimpleNamespace(user_id="cred-user", resource="https://api.example.com")
        request = SimpleNamespace(client=client, credential=credential)
        token = {"access_token": "at", "refresh_token": "rt"}

        save_token(token, request, session)

        added = session.add.call_args_list[0].args[0]
        assert added.user_id == "cred-user"
        # The audience is only what the grant passes in (#1686).
        assert added.resource is None
        # Defaults applied for absent token fields.
        assert added.token_type == "Bearer"
        assert added.expires_in == 3600
        assert added.scope == ""

    def test_resource_is_the_audience_the_grant_passes(self) -> None:
        session = MagicMock()
        session.execute.return_value.scalar_one.return_value = "hashed"
        client = _make_client()
        # A ``resource`` in the request data is not read: the grant settles
        # the audience while it validates the token request (#1686).
        request = SimpleNamespace(
            client=client,
            user=SimpleNamespace(user_id="u1"),
            data={"resource": "https://from-data"},
        )
        token = {"access_token": "at", "refresh_token": "rt"}

        save_token(token, request, session, resource="https://memory.example.test/mcp")

        added = session.add.call_args_list[0].args[0]
        assert added.resource == "https://memory.example.test/mcp"

    def test_raises_value_error_when_user_id_missing(self) -> None:
        session = MagicMock()
        session.execute.return_value.scalar_one.return_value = "hashed"
        client = _make_client()
        # request.user.user_id is falsy AND no credential → ValueError branch.
        request = SimpleNamespace(client=client, user=SimpleNamespace(user_id=None))
        token = {"access_token": "at"}

        with pytest.raises(ValueError, match="User ID required"):
            save_token(token, request, session)
        session.add.assert_not_called()


# ===========================================================================
# _generate_token_with_expiry + grant generate_token overrides
# ===========================================================================


class TestGenerateToken:
    """The shared token generator + both grant overrides produce a token dict."""

    def test_generate_token_with_expiry_shape(self) -> None:
        client = _make_client()
        token = _generate_token_with_expiry("authorization_code", client, 600, "memory:read")

        assert token["token_type"] == "Bearer"
        assert isinstance(token["access_token"], str) and token["access_token"]
        assert isinstance(token["refresh_token"], str) and token["refresh_token"]
        assert token["expires_in"] == 600
        assert token["scope"] == "memory:read"
        # access_token and refresh_token are independently random.
        assert token["access_token"] != token["refresh_token"]

    def _grant_with_request(self, grant: Any) -> Any:
        grant.request = MagicMock()
        grant.request.client = _make_client()
        return grant

    def test_authorization_code_generate_token_defaults(self) -> None:
        grant = self._grant_with_request(_make_authz_grant())
        grant.GRANT_TYPE = "authorization_code"
        token = grant.generate_token(scope="memory:read")
        assert token["expires_in"] == AuthorizationCodeGrant.TOKEN_EXPIRES_IN == 3600
        assert token["scope"] == "memory:read"

    def test_authorization_code_generate_token_explicit_args(self) -> None:
        grant = self._grant_with_request(_make_authz_grant())
        token = grant.generate_token(scope="s", grant_type="authorization_code", expires_in=99)
        assert token["expires_in"] == 99

    def test_refresh_generate_token_defaults(self) -> None:
        grant = self._grant_with_request(_make_refresh_grant())
        grant.GRANT_TYPE = "refresh_token"
        token = grant.generate_token(scope="memory:write")
        assert token["expires_in"] == RefreshTokenGrant.TOKEN_EXPIRES_IN == 3600
        assert token["scope"] == "memory:write"

    def test_refresh_generate_token_explicit_expires_in(self) -> None:
        grant = self._grant_with_request(_make_refresh_grant())
        token = grant.generate_token(scope="s", grant_type="refresh_token", expires_in=7)
        assert token["expires_in"] == 7


# ===========================================================================
# AuthorizationCodeGrant.save_authorization_code
# ===========================================================================


class TestSaveAuthorizationCode:
    """The code stores what the validated authorization request carried (#1686)."""

    @pytest.fixture(autouse=True)
    def _frontend_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test")
        monkeypatch.delenv("MCP_BASE_PATH", raising=False)

    def _request(self, params: dict[str, str], **kw: Any) -> SimpleNamespace:
        base: dict[str, Any] = {
            "client": _make_client(),
            # The consent's browser session is still live (#1770).
            "user": SimpleNamespace(user_id="user-abc", session_is_live=lambda: True),
            "payload": BasicOAuth2Payload(
                {"redirect_uri": "https://example.com/cb", "scope": "memory:read", **params}
            ),
        }
        base.update(kw)
        return SimpleNamespace(**base)

    def _added(self, grant: AuthorizationCodeGrant) -> OAuth2AuthorizationCode:
        return grant.server.db_session.add.call_args_list[0].args[0]

    def test_saves_pkce_resource_and_redirect_uri(self) -> None:
        grant = _make_authz_grant()
        request = self._request(
            {
                "code_challenge": "challenge-xyz",
                "code_challenge_method": "S256",
                "resource": "https://memory.example.test/mcp/",
            }
        )

        result = grant.save_authorization_code("authcode-1", request)

        added = self._added(grant)
        assert result is added
        assert added.code == "authcode-1"
        assert added.client_id == "oauth_test123"
        assert added.user_id == "user-abc"
        assert added.code_challenge == "challenge-xyz"
        assert added.code_challenge_method == "S256"
        # Stored as the published identifier (``/mcp`` and ``/mcp/`` are one).
        assert added.resource == "https://memory.example.test/mcp"
        assert added.redirect_uri == "https://example.com/cb"
        # 10-minute expiry window stamped.
        assert added.expires_at > added.auth_time
        grant.server.db_session.commit.assert_called_once()

    def test_stores_the_granted_scope(self) -> None:
        grant = _make_authz_grant()
        # memory:admin is not registered by the client; the last scope is not
        # defined by the server. Both are dropped.
        request = self._request({"scope": "memory:write memory:admin other:scope memory:read"})

        grant.save_authorization_code("authcode-2", request)

        assert self._added(grant).scope == "memory:write memory:read"

    def test_request_without_scope_gets_registered_scope(self) -> None:
        grant = _make_authz_grant()
        request = self._request({})
        request.payload = BasicOAuth2Payload({"redirect_uri": "https://example.com/cb"})

        grant.save_authorization_code("authcode-3", request)

        assert self._added(grant).scope == "memory:read memory:write"

    def test_request_without_pkce_or_resource(self) -> None:
        grant = _make_authz_grant()
        request = self._request({})

        grant.save_authorization_code("authcode-4", request)

        added = self._added(grant)
        assert added.code_challenge is None
        assert added.code_challenge_method is None
        assert added.resource is None

    def test_raises_value_error_when_user_id_missing(self) -> None:
        grant = _make_authz_grant()
        request = self._request({}, user=SimpleNamespace(user_id=None))

        with pytest.raises(ValueError, match="User ID required for authorization"):
            grant.save_authorization_code("authcode-x", request)
        grant.server.db_session.add.assert_not_called()

    def test_share_locks_the_owner_before_checking_the_session(self) -> None:
        # #1770: users FOR KEY SHARE first (the order the reset and every
        # other grant path keep), then the session re-check, then the INSERT.
        grant = _make_authz_grant()
        order: list[str] = []
        session = grant.server.db_session
        session.get_bind.return_value.dialect.name = "sqlite"
        session.query.return_value.filter_by.return_value.with_for_update.side_effect = (
            lambda **kw: order.append(f"lock:{kw}") or MagicMock()
        )
        request = self._request(
            {},
            user=SimpleNamespace(
                user_id="user-abc", session_is_live=lambda: order.append("check") or True
            ),
        )
        session.add.side_effect = lambda code: order.append("add")

        grant.save_authorization_code("authcode-5", request)

        assert order == ["lock:{'read': True, 'key_share': True}", "check", "add"]
        session.query.return_value.filter_by.assert_called_with(user_id="user-abc")

    def test_refuses_the_code_when_the_session_is_gone(self) -> None:
        # The reset deleted the browser sessions before releasing the owner
        # lock: once this consent gets the lock it must not write a code the
        # reset could not see. Authlib turns the error into access_denied.
        grant = _make_authz_grant()
        request = self._request(
            {}, user=SimpleNamespace(user_id="user-abc", session_is_live=lambda: False)
        )

        with pytest.raises(AccessDeniedError):
            grant.save_authorization_code("authcode-6", request)
        grant.server.db_session.add.assert_not_called()
        grant.server.db_session.commit.assert_not_called()

    def test_refuses_the_code_when_the_user_row_is_gone(self) -> None:
        # An erasure deleted the users row in the transaction that held it;
        # a consent that waited finds no owner even with a live session.
        grant = _make_authz_grant()
        session = grant.server.db_session
        session.query.return_value.filter_by.return_value.with_for_update.return_value.first.return_value = None
        request = self._request(
            {"state": "st-1"},
            user=SimpleNamespace(user_id="user-abc", session_is_live=lambda: True),
        )

        with pytest.raises(AccessDeniedError) as excinfo:
            grant.save_authorization_code("authcode-8", request)
        session.add.assert_not_called()
        # Carried so Authlib answers with the redirect, not a bare error body
        # (Authlib copies the request's state onto the error itself).
        assert excinfo.value.redirect_uri == "https://example.com/cb"

    def test_owner_lock_timeout_is_temporarily_unavailable(self) -> None:
        # A reset or erasure held the owner row past the grant's wait: the
        # client is told to retry, nothing is written.
        from sqlalchemy.exc import OperationalError

        grant = _make_authz_grant()
        session = grant.server.db_session
        session.get_bind.return_value.dialect.name = "postgresql"
        orig = Exception("lock timeout")
        orig.pgcode = _PG_LOCK_NOT_AVAILABLE  # type: ignore[attr-defined]
        session.query.return_value.filter_by.return_value.with_for_update.return_value.first.side_effect = OperationalError(
            "SELECT", {}, orig
        )
        request = self._request(
            {}, user=SimpleNamespace(user_id="user-abc", session_is_live=lambda: True)
        )

        with pytest.raises(TemporarilyUnavailableError) as excinfo:
            grant.save_authorization_code("authcode-9", request)
        assert excinfo.value.error == "temporarily_unavailable"
        assert excinfo.value.redirect_uri == "https://example.com/cb"
        session.add.assert_not_called()

    def test_refuses_a_user_object_that_cannot_vouch_for_its_session(self) -> None:
        # No hook at all (not our _OAuthUser) → fail closed.
        grant = _make_authz_grant()
        request = self._request({}, user=SimpleNamespace(user_id="user-abc"))

        with pytest.raises(AccessDeniedError):
            grant.save_authorization_code("authcode-7", request)
        grant.server.db_session.add.assert_not_called()


# ===========================================================================
# browser_session_is_live (#1770)
# ===========================================================================


class TestBrowserSessionIsLive:
    """Fails closed: no cookie, no store, not a member → False; never refreshes a TTL."""

    def _manager(self, monkeypatch: pytest.MonkeyPatch, holds: bool) -> MagicMock:
        from auth import oauth2_server

        manager = MagicMock()
        manager.session_holds_user.return_value = holds
        monkeypatch.setattr(oauth2_server, "get_session_manager", lambda: manager)
        return manager

    def test_member_of_the_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = self._manager(monkeypatch, True)
        assert browser_session_is_live("sid", "u-1") is True
        # Membership, judged as the reset judges it; get_session (which
        # refreshes the TTL) is not what is asked.
        manager.session_holds_user.assert_called_once_with("sid", "u-1")
        manager.get_session.assert_not_called()

    def test_no_cookie(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = self._manager(monkeypatch, True)
        assert browser_session_is_live(None, "u-1") is False
        assert browser_session_is_live("", "u-1") is False
        manager.session_holds_user.assert_not_called()

    def test_not_a_member_or_session_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._manager(monkeypatch, False)
        assert browser_session_is_live("sid", "u-1") is False

    def test_no_session_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from auth import oauth2_server

        monkeypatch.setattr(oauth2_server, "get_session_manager", lambda: None)
        assert browser_session_is_live("sid", "u-1") is False

    def test_oauth_user_delegates_with_its_own_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = self._manager(monkeypatch, True)
        assert _OAuthUser("u-1", "a@b", session_id="sid-9").session_is_live() is True
        manager.session_holds_user.assert_called_once_with("sid-9", "u-1")
        assert _OAuthUser("u-1", "a@b").session_is_live() is False


class TestShareLockOwner:
    """users FOR KEY SHARE with a bounded wait (#1770)."""

    def _session(self, dialect: str) -> MagicMock:
        session = MagicMock()
        session.get_bind.return_value.dialect.name = dialect
        return session

    def test_sets_the_lock_timeout_on_postgres_then_locks(self) -> None:
        session = self._session("postgresql")
        events: list[str] = []
        session.execute.side_effect = lambda stmt: events.append(str(stmt))
        query = session.query.return_value.filter_by.return_value.with_for_update.return_value
        query.first.side_effect = lambda: events.append("lock") or ("u-1",)

        assert share_lock_owner(session, "u-1") is True
        # #1878: the bound covers the owner row only — it is lifted before
        # the caller locks anything else in the transaction.
        assert events == [
            "SET LOCAL lock_timeout = '5000ms'",
            "lock",
            "SET LOCAL lock_timeout = '0'",
        ]
        session.query.return_value.filter_by.assert_called_once_with(user_id="u-1")
        session.query.return_value.filter_by.return_value.with_for_update.assert_called_once_with(
            read=True, key_share=True
        )

    def test_skips_the_timeout_statement_off_postgres(self) -> None:
        session = self._session("sqlite")
        share_lock_owner(session, "u-1")
        session.execute.assert_not_called()

    def test_reports_a_missing_row(self) -> None:
        session = self._session("postgresql")
        session.query.return_value.filter_by.return_value.with_for_update.return_value.first.return_value = None
        assert share_lock_owner(session, "u-1") is False

    def test_lock_wait_timeout_becomes_owner_lock_timeout(self) -> None:
        from sqlalchemy.exc import OperationalError

        session = self._session("postgresql")
        orig = Exception("canceling statement due to lock timeout")
        orig.pgcode = _PG_LOCK_NOT_AVAILABLE  # type: ignore[attr-defined]
        session.query.return_value.filter_by.return_value.with_for_update.return_value.first.side_effect = OperationalError(
            "SELECT", {}, orig
        )
        with pytest.raises(OwnerLockTimeout):
            share_lock_owner(session, "u-1")
        # The failed statement aborted the transaction: no reset is sent.
        session.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_the_timeout_does_not_outlive_the_owner_lock(self, async_engine) -> None:
        """#1878, against PostgreSQL: after the owner lock, the same
        transaction waits on its next lock without the 5s bound.

        ``async_engine`` is requested for the schema it creates (and its skip
        when there is no database); the lock itself runs on a sync session,
        off the loop, as the grant paths do.
        """
        import asyncio

        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import Session

        from config.database import to_sync_database_url
        from tests.conftest import TEST_DATABASE_URL

        def _lock_then_show() -> tuple[bool, str]:
            engine = create_engine(to_sync_database_url(TEST_DATABASE_URL))
            try:
                with Session(engine) as session:
                    found = share_lock_owner(session, "no-such-user-1878")
                    return found, session.execute(text("SHOW lock_timeout")).scalar_one()
            finally:
                engine.dispose()

        assert await asyncio.to_thread(_lock_then_show) == (False, "0")

    def test_other_database_errors_propagate(self) -> None:
        from sqlalchemy.exc import OperationalError

        session = self._session("postgresql")
        orig = Exception("connection lost")
        orig.pgcode = "57P01"  # type: ignore[attr-defined]
        session.query.return_value.filter_by.return_value.with_for_update.return_value.first.side_effect = OperationalError(
            "SELECT", {}, orig
        )
        with pytest.raises(OperationalError):
            share_lock_owner(session, "u-1")


# ===========================================================================
# AuthorizationCodeGrant query / delete / authenticate
# ===========================================================================


class TestAuthorizationCodeQueryDelete:
    def test_query_authorization_code_found(self) -> None:
        # The row is read with SELECT ... FOR UPDATE (#1686).
        grant = _make_authz_grant()
        code = _make_authz_code()
        grant.server.db_session.query().filter_by().filter().with_for_update().first.return_value = code

        result = grant.query_authorization_code("the-code-1234567890", _make_client())
        assert result is code

    def test_query_authorization_code_not_found(self) -> None:
        grant = _make_authz_grant()
        grant.server.db_session.query().filter_by().filter().with_for_update().first.return_value = None

        result = grant.query_authorization_code("missing", _make_client())
        assert result is None

    def test_query_authorization_code_expired_returns_none(self) -> None:
        grant = _make_authz_grant()
        expired = _make_authz_code(expires_at=utcnow() - timedelta(seconds=1))
        grant.server.db_session.query().filter_by().filter().with_for_update().first.return_value = expired

        result = grant.query_authorization_code("the-code-1234567890", _make_client())
        assert result is None

    def test_delete_authorization_code_is_a_no_op(self) -> None:
        # save_token consumed the code in the token's transaction (#1686).
        grant = _make_authz_grant()
        code = _make_authz_code()

        grant.delete_authorization_code(code)

        grant.server.db_session.delete.assert_not_called()
        grant.server.db_session.commit.assert_not_called()

    def _exchange_grant(self, deleted_rows: int) -> AuthorizationCodeGrant:
        grant = _make_authz_grant()
        grant.request = SimpleNamespace(
            client=_make_client(),
            user=SimpleNamespace(user_id="user-abc"),
            authorization_code=_make_authz_code(id=7),
        )
        grant.server.db_session.query().filter_by().delete.return_value = deleted_rows
        grant.server.db_session.reset_mock()
        return grant

    def test_save_token_consumes_the_code_with_the_token(self) -> None:
        grant = self._exchange_grant(deleted_rows=1)

        grant.save_token({"access_token": "at", "refresh_token": "rt", "scope": "memory:read"})

        session = grant.server.db_session
        session.query.assert_called_once_with(OAuth2AuthorizationCode)
        session.query().filter_by.assert_called_with(id=7)
        added = session.add.call_args_list[0].args[0]
        assert isinstance(added, OAuth2Token)
        session.commit.assert_called_once()
        session.rollback.assert_not_called()

    def test_save_token_refuses_a_code_already_consumed(self) -> None:
        from authlib.oauth2.rfc6749.errors import InvalidGrantError

        grant = self._exchange_grant(deleted_rows=0)

        with pytest.raises(InvalidGrantError):
            grant.save_token({"access_token": "at", "refresh_token": "rt"})

        session = grant.server.db_session
        session.add.assert_not_called()
        session.commit.assert_not_called()
        session.rollback.assert_called_once()

    def test_authenticate_user_wraps_user_id(self) -> None:
        grant = _make_authz_grant()
        code = _make_authz_code(user_id="user-deadbeef")

        user = grant.authenticate_user(code)
        assert isinstance(user, _OAuthUser)
        assert user.user_id == "user-deadbeef"
        assert user.get_user_id() == "user-deadbeef"


# ===========================================================================
# RefreshTokenGrant
# ===========================================================================


class TestRefreshTokenGrant:
    def test_authenticate_refresh_token_active(self) -> None:
        grant = _make_refresh_grant()
        token = _make_token(refresh_token="rt-active", refresh_token_revoked_at=None)
        # The row is read with SELECT ... FOR UPDATE (#1686).
        grant.server.db_session.query().filter().with_for_update().first.return_value = token

        result = grant.authenticate_refresh_token("rt-active")
        assert result is token

    def test_authenticate_refresh_token_inactive_returns_none(self) -> None:
        grant = _make_refresh_grant()
        # Revoked refresh token → is_refresh_token_active() False → None + warn.
        token = _make_token(refresh_token="rt-revoked", refresh_token_revoked_at=utcnow())
        grant.server.db_session.query().filter().with_for_update().first.return_value = token

        result = grant.authenticate_refresh_token("rt-revoked")
        assert result is None

    def test_authenticate_refresh_token_with_the_revoked_flag_returns_none(self) -> None:
        # A row whose ``revoked`` flag is set is dead even when the refresh
        # column was never stamped.
        grant = _make_refresh_grant()
        token = _make_token(refresh_token="rt-flagged", refresh_token_revoked_at=None, revoked=True)
        grant.server.db_session.query().filter().with_for_update().first.return_value = token

        assert grant.authenticate_refresh_token("rt-flagged") is None

    def test_authenticate_refresh_token_locks_the_owner_first(self) -> None:
        # #1738: the owner's users row is share-locked before the token row,
        # in the same order as a password reset, so a reset cannot miss a
        # token minted by a racing refresh.
        grant = _make_refresh_grant()
        session = grant.server.db_session
        token = _make_token(refresh_token="rt-active", refresh_token_revoked_at=None)
        session.query().filter().scalar.return_value = "owner-1"
        session.query().filter().with_for_update().first.return_value = token
        session.reset_mock()

        assert grant.authenticate_refresh_token("rt-active") is token

        locks = [c for c in session.mock_calls if c[0].endswith("with_for_update")]
        assert locks[0].kwargs == {"read": True, "key_share": True}
        assert locks[-1].kwargs == {}
        queried = [c.args[0] for c in session.mock_calls if c[0] == "query"]
        assert queried[1] is User.user_id

    def test_authenticate_refresh_token_not_found(self) -> None:
        grant = _make_refresh_grant()
        grant.server.db_session.query().filter().with_for_update().first.return_value = None

        result = grant.authenticate_refresh_token("nope")
        assert result is None

    def test_authenticate_user_wraps_credential(self) -> None:
        grant = _make_refresh_grant()
        token = _make_token(user_id="refresh-user")

        user = grant.authenticate_user(token)
        assert isinstance(user, _OAuthUser)
        assert user.user_id == "refresh-user"

    def test_revoke_old_credential_is_a_no_op(self) -> None:
        # save_token revoked the old pair in the new token's transaction (#1686).
        grant = _make_refresh_grant()
        token = _make_token(access_token_revoked_at=None, refresh_token_revoked_at=None)

        grant.revoke_old_credential(token)

        grant.server.db_session.commit.assert_not_called()

    def _rotation_grant(self, updated_rows: int) -> RefreshTokenGrant:
        grant = _make_refresh_grant()
        grant.request = SimpleNamespace(
            client=_make_client(),
            user=SimpleNamespace(user_id="user-abc"),
            refresh_token=_make_token(id=11),
        )
        grant.server.db_session.query().filter().update.return_value = updated_rows
        grant.server.db_session.reset_mock()
        return grant

    def test_save_token_revokes_the_old_pair_with_the_new_token(self) -> None:
        grant = self._rotation_grant(updated_rows=1)

        grant.save_token({"access_token": "at-new", "refresh_token": "rt-new"})

        session = grant.server.db_session
        session.query.assert_called_once_with(OAuth2Token)
        values = session.query().filter().update.call_args.args[0]
        assert {column.key for column in values} == {
            "access_token_revoked_at",
            "refresh_token_revoked_at",
        }
        assert isinstance(session.add.call_args_list[0].args[0], OAuth2Token)
        session.commit.assert_called_once()
        session.rollback.assert_not_called()

    def test_save_token_refuses_a_refresh_token_already_rotated(self) -> None:
        from authlib.oauth2.rfc6749.errors import InvalidGrantError

        grant = self._rotation_grant(updated_rows=0)

        with pytest.raises(InvalidGrantError):
            grant.save_token({"access_token": "at-new", "refresh_token": "rt-new"})

        session = grant.server.db_session
        session.add.assert_not_called()
        session.commit.assert_not_called()
        session.rollback.assert_called_once()


# ===========================================================================
# OAuth2AuthorizationServer construction + wrappers + factory
# ===========================================================================


class _SettingsStub:
    def __init__(self, pkce_required: bool = True) -> None:
        self.oauth_pkce_required = pkce_required
        self.oauth_device_polling_interval = 5


class TestServerConstruction:
    """Full ``__init__`` path: build a real server over a mock session."""

    def test_init_registers_grants_with_pkce_required(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mod, "get_settings", lambda: _SettingsStub(pkce_required=True))
        session = MagicMock()

        wrapper = OAuth2AuthorizationServer(session, host_profile="default")

        assert wrapper.db_session is session
        # The inner server is a real Authlib AuthorizationServer subclass and
        # carries the session for grant access.
        assert wrapper.server.db_session is session
        # Authlib stores registered token grants internally as
        # ``[(grant_cls, extensions_or_None), ...]``; the three grant classes
        # must all be present after construction.
        registered = {grant_cls for grant_cls, _ext in wrapper.server._token_grants}
        assert AuthorizationCodeGrant in registered
        assert RefreshTokenGrant in registered
        assert len(wrapper.server._token_grants) == 3
        # query_client / save_token wired as callables on the inner server.
        assert callable(wrapper.server.query_client)
        assert callable(wrapper.server.save_token)

    def test_register_grants_pkce_disabled_skips_codechallenge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mod, "get_settings", lambda: _SettingsStub(pkce_required=False))
        wrapper = OAuth2AuthorizationServer.__new__(OAuth2AuthorizationServer)
        wrapper.server = MagicMock()

        wrapper._register_grants()

        # The authorization-code grant is registered WITHOUT the CodeChallenge
        # extension list (emergency rollback path → single positional arg).
        authz_calls = [
            c
            for c in wrapper.server.register_grant.call_args_list
            if c.args and c.args[0] is AuthorizationCodeGrant
        ]
        assert len(authz_calls) == 1
        assert len(authz_calls[0].args) == 1  # no extensions list

    def test_register_grants_pkce_enabled_attaches_codechallenge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mod, "get_settings", lambda: _SettingsStub(pkce_required=True))
        wrapper = OAuth2AuthorizationServer.__new__(OAuth2AuthorizationServer)
        wrapper.server = MagicMock()

        wrapper._register_grants()

        authz_calls = [
            c
            for c in wrapper.server.register_grant.call_args_list
            if c.args and c.args[0] is AuthorizationCodeGrant
        ]
        assert len(authz_calls) == 1
        # PKCE-on path passes an extensions list as the second positional arg.
        assert len(authz_calls[0].args) == 2
        extensions = authz_calls[0].args[1]
        assert isinstance(extensions, list) and len(extensions) == 1

    def test_query_client_func_delegates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        client = _make_client()
        session = MagicMock()
        session.query.return_value.filter_by.return_value.first.return_value = client

        wrapper = OAuth2AuthorizationServer(session, host_profile="default")
        # The closure assigned to server.query_client uses module ``query_client``.
        assert wrapper.server.query_client("oauth_test123") is client

    def test_save_token_func_delegates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        session = MagicMock()
        session.execute.return_value.scalar_one.return_value = "hashed"
        wrapper = OAuth2AuthorizationServer(session, host_profile="default")

        request = SimpleNamespace(client=_make_client(), user=SimpleNamespace(user_id="u-save"))
        wrapper.server.save_token({"access_token": "a", "refresh_token": "r"}, request)

        added = session.add.call_args_list[0].args[0]
        assert isinstance(added, OAuth2Token)
        assert added.user_id == "u-save"


class TestServerWrapperDelegation:
    """The thin public methods forward to the wrapped Authlib server."""

    def _wrapper(self) -> OAuth2AuthorizationServer:
        wrapper = OAuth2AuthorizationServer.__new__(OAuth2AuthorizationServer)
        wrapper.db_session = MagicMock()
        wrapper.server = MagicMock()
        return wrapper

    def test_get_consent_grant_delegates(self) -> None:
        wrapper = self._wrapper()
        wrapper.server.get_consent_grant.return_value = "consent"
        result = wrapper.get_consent_grant(request="req", end_user="eu")
        assert result == "consent"
        wrapper.server.get_consent_grant.assert_called_once_with(request="req", end_user="eu")

    def test_create_authorization_response_passes_the_grant(self) -> None:
        wrapper = self._wrapper()
        wrapper.server.create_oauth2_request.return_value = "oauth-req"
        wrapper.server.get_authorization_grant.return_value = "the-grant"
        wrapper.server.create_authorization_response.return_value = "authz-resp"

        result = wrapper.create_authorization_response("req", grant_user="gu")

        assert result == "authz-resp"
        wrapper.server.create_oauth2_request.assert_called_once_with("req")
        wrapper.server.get_authorization_grant.assert_called_once_with("oauth-req")
        wrapper.server.create_authorization_response.assert_called_once_with(
            "oauth-req", grant_user="gu", grant="the-grant"
        )

    def test_create_authorization_response_unsupported_response_type(self) -> None:
        from authlib.oauth2.rfc6749.errors import UnsupportedResponseTypeError

        wrapper = self._wrapper()
        oauth_request = SimpleNamespace(payload=SimpleNamespace(state="st"))
        wrapper.server.create_oauth2_request.return_value = oauth_request
        wrapper.server.get_authorization_grant.side_effect = UnsupportedResponseTypeError(
            "unsupported", "token"
        )
        wrapper.server.handle_error_response.return_value = "error-resp"

        result = wrapper.create_authorization_response("req", grant_user="gu")

        assert result == "error-resp"
        error = wrapper.server.handle_error_response.call_args.args[1]
        assert error.state == "st"
        wrapper.server.create_authorization_response.assert_not_called()

    def test_create_token_response_delegates(self) -> None:
        wrapper = self._wrapper()
        wrapper.server.create_token_response.return_value = "tok-resp"
        result = wrapper.create_token_response("req")
        assert result == "tok-resp"
        wrapper.server.create_token_response.assert_called_once_with("req")

    def test_validate_consent_request_delegates(self) -> None:
        wrapper = self._wrapper()
        wrapper.server.validate_consent_request.return_value = "validated"
        result = wrapper.validate_consent_request("req")
        assert result == "validated"
        wrapper.server.validate_consent_request.assert_called_once_with("req")


class TestFactory:
    def test_create_authorization_server_returns_wrapper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        session = MagicMock()

        server = create_authorization_server(session, host_profile="default")

        assert isinstance(server, OAuth2AuthorizationServer)
        assert server.db_session is session


# ===========================================================================
# _OAuthUser
# ===========================================================================


class TestOAuthUser:
    def test_defaults(self) -> None:
        user = _OAuthUser()
        assert user.user_id == ""
        assert user.email is None
        assert user.get_user_id() == ""

    def test_with_values(self) -> None:
        user = _OAuthUser(user_id="sub-1", email="a@b.com")
        assert user.get_user_id() == "sub-1"
        assert user.email == "a@b.com"


# ===========================================================================
# DeviceAuthorizationGrant
# ===========================================================================


class TestDeviceAuthorizationGrant:
    """Polling-loop grant: credential lookup, user-grant resolution, backoff."""

    def test_generate_token_without_user_skips_identity(self) -> None:
        grant = _make_device_grant()
        grant.request = MagicMock()
        grant.request.client = _make_client()
        grant.GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

        token = grant.generate_token(scope="memory:read")

        assert token["token_type"] == "Bearer"
        assert token["scope"] == "memory:read"
        # No user → no identity lookup, so no user_email/workspace keys.
        assert "user_email" not in token

    @staticmethod
    def _stub_identity_lookups(grant: Any, user_row: Any, workspace: Any) -> None:
        """Wire ``db_session.query(...)`` to distinct chains for User vs Workspace.

        Workspace uses the longer ``filter_by(...).filter(...).first()`` chain
        because production filters soft-deleted rows.
        """
        from models.auth import User

        user_chain = MagicMock()
        user_chain.filter_by.return_value.first.return_value = user_row
        ws_chain = MagicMock()
        ws_chain.filter_by.return_value.filter.return_value.first.return_value = workspace
        grant.server.db_session.query.side_effect = lambda model: (
            user_chain if model is User else ws_chain
        )

    def _device_grant_with_request(self) -> DeviceAuthorizationGrant:
        grant = _make_device_grant()
        grant.request = MagicMock()
        grant.request.client = _make_client()
        grant.GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
        return grant

    def test_generate_token_injects_identity(self) -> None:
        from uuid import uuid4

        grant = self._device_grant_with_request()
        ws_uuid = uuid4()
        user_row = MagicMock(email="dave@example.com", current_workspace_id=ws_uuid)
        workspace = MagicMock(id=ws_uuid)
        workspace.name = "dave-ws"
        self._stub_identity_lookups(grant, user_row, workspace)

        token = grant.generate_token(user=MagicMock(user_id="sub-dave"), scope="memory:read")

        assert token["user_email"] == "dave@example.com"
        assert token["workspace_id"] == str(ws_uuid)
        assert token["workspace_name"] == "dave-ws"

    def test_generate_token_skips_soft_deleted_workspace(self) -> None:
        from uuid import uuid4

        grant = self._device_grant_with_request()
        user_row = MagicMock(email="erin@example.com", current_workspace_id=uuid4())
        # workspace=None mimics the soft-delete filter excluding the row.
        self._stub_identity_lookups(grant, user_row, None)

        token = grant.generate_token(user=MagicMock(user_id="sub-erin"), scope="memory:read")

        assert token["user_email"] == "erin@example.com"
        assert "workspace_id" not in token
        assert "workspace_name" not in token

    def test_generate_token_user_without_current_workspace(self) -> None:
        grant = self._device_grant_with_request()
        user_row = MagicMock(email="frank@example.com", current_workspace_id=None)
        self._stub_identity_lookups(grant, user_row, None)

        token = grant.generate_token(user=MagicMock(user_id="sub-frank"), scope="memory:read")

        assert token["user_email"] == "frank@example.com"
        assert "workspace_id" not in token

    def test_generate_token_user_row_not_found(self) -> None:
        grant = self._device_grant_with_request()
        # user_id present but no matching User row → identity skipped entirely.
        self._stub_identity_lookups(grant, None, None)

        token = grant.generate_token(user=MagicMock(user_id="sub-ghost"), scope="memory:read")

        assert "user_email" not in token
        assert "workspace_id" not in token

    def _consuming_grant(self, deleted_rows: int) -> DeviceAuthorizationGrant:
        grant = _make_device_grant()
        grant.request = SimpleNamespace(
            client=_make_client(),
            user=SimpleNamespace(user_id="user-abc"),
            credential=_make_device(id=21, user_id="user-abc"),
        )
        grant.server.db_session.query().filter_by().delete.return_value = deleted_rows
        grant.server.db_session.reset_mock()
        return grant

    def test_save_token_consumes_the_device_code_with_the_token(self) -> None:
        grant = self._consuming_grant(deleted_rows=1)

        grant.save_token({"access_token": "at", "refresh_token": "rt"})

        session = grant.server.db_session
        session.query.assert_called_once_with(OAuth2DeviceCode)
        session.query().filter_by.assert_called_with(id=21)
        assert isinstance(session.add.call_args_list[0].args[0], OAuth2Token)
        session.commit.assert_called_once()

    def test_save_token_refuses_a_device_code_already_used(self) -> None:
        from authlib.oauth2.rfc6749.errors import InvalidGrantError

        grant = self._consuming_grant(deleted_rows=0)

        with pytest.raises(InvalidGrantError):
            grant.save_token({"access_token": "at", "refresh_token": "rt"})

        session = grant.server.db_session
        session.add.assert_not_called()
        session.commit.assert_not_called()
        session.rollback.assert_called_once()

    def test_query_device_credential_found(self) -> None:
        grant = _make_device_grant()
        device = _make_device()
        grant.server.db_session.query().filter_by().filter().with_for_update().first.return_value = device

        assert grant.query_device_credential("dev-code-abc") is device

    def test_query_device_credential_not_found(self) -> None:
        grant = _make_device_grant()
        grant.server.db_session.query().filter_by().filter().with_for_update().first.return_value = None

        assert grant.query_device_credential("missing") is None

    def test_query_user_grant_authorized(self) -> None:
        grant = _make_device_grant()
        device = _make_device(authorized_at=utcnow() - timedelta(seconds=10), user_id="user-ok")
        grant.server.db_session.query().filter_by().filter().first.return_value = device

        user, approved = grant.query_user_grant("ABCD1234")
        assert approved is True
        assert user.get_user_id() == "user-ok"

    def test_query_user_grant_denied(self) -> None:
        grant = _make_device_grant()
        device = _make_device(denied_at=utcnow() - timedelta(seconds=5))
        grant.server.db_session.query().filter_by().filter().first.return_value = device

        _user, approved = grant.query_user_grant("ABCD1234")
        assert approved is False

    def test_query_user_grant_pending_returns_none(self) -> None:
        grant = _make_device_grant()
        device = _make_device()  # neither authorized nor denied
        grant.server.db_session.query().filter_by().filter().first.return_value = device

        assert grant.query_user_grant("ABCD1234") is None

    def test_query_user_grant_expired_returns_none(self) -> None:
        grant = _make_device_grant()
        device = _make_device(expires_at=utcnow() - timedelta(seconds=1))
        grant.server.db_session.query().filter_by().filter().first.return_value = device

        assert grant.query_user_grant("ABCD1234") is None

    def test_query_user_grant_not_found(self) -> None:
        grant = _make_device_grant()
        grant.server.db_session.query().filter_by().filter().first.return_value = None

        assert grant.query_user_grant("NONEXIST") is None

    def test_should_slow_down_first_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        grant = _make_device_grant()
        device = _make_device(last_polled_at=None)

        assert grant.should_slow_down(device) is False
        assert device.last_polled_at is not None

    def test_should_slow_down_rapid_poll(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        grant = _make_device_grant()
        device = _make_device(last_polled_at=utcnow() - timedelta(seconds=1))

        # polling_interval is 5s; 1s elapsed → slow down.
        assert grant.should_slow_down(device) is True

    def test_should_slow_down_after_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        grant = _make_device_grant()
        device = _make_device(last_polled_at=utcnow() - timedelta(seconds=10))

        assert grant.should_slow_down(device) is False


# ===========================================================================
# Inner CustomAuthorizationServer methods
# ===========================================================================


class TestCustomAuthorizationServerMethods:
    """create_oauth2_request / handle_response / send_signal on the inner server."""

    def _inner_server(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        monkeypatch.setattr(mod, "get_settings", _SettingsStub)
        return OAuth2AuthorizationServer(MagicMock(), host_profile="default").server

    def test_create_oauth2_request_passthrough(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from authlib.oauth2 import OAuth2Request

        server = self._inner_server(monkeypatch)
        # An already-OAuth2Request instance is returned unchanged.
        existing = OAuth2Request("POST", "https://example.com/token")
        assert server.create_oauth2_request(existing) is existing

    def test_create_oauth2_request_wraps_starlette(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from starlette.requests import Request as StarletteRequest

        from auth.starlette_oauth2_request import StarletteOAuth2Request

        server = self._inner_server(monkeypatch)
        # Use an https scheme so Authlib's StarletteOAuth2Request does not raise
        # InsecureTransportError during construction.
        scope = {
            "type": "http",
            "scheme": "https",
            "method": "POST",
            "path": "/token",
            "server": ("example.com", 443),
            "query_string": b"",
            "headers": [],
        }
        starlette_req = StarletteRequest(scope)

        wrapped = server.create_oauth2_request(starlette_req)
        assert isinstance(wrapped, StarletteOAuth2Request)

    def test_create_oauth2_request_rejects_unknown_type(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = self._inner_server(monkeypatch)
        with pytest.raises(TypeError, match="Unsupported request type"):
            server.create_oauth2_request(object())

    def test_handle_response_builds_simple_response(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = self._inner_server(monkeypatch)
        headers = [("Content-Type", "application/json"), ("Location", "https://cb?code=x")]

        resp = server.handle_response(302, '{"a": 1}', headers)

        assert resp.status_code == 302
        assert resp.body == '{"a": 1}'
        assert resp.headers == headers
        # Location header extracted (case-insensitive) for redirect handling.
        assert resp.location == "https://cb?code=x"

    def test_handle_response_no_location(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = self._inner_server(monkeypatch)
        resp = server.handle_response(200, "body", [("Content-Type", "application/json")])
        assert resp.location is None

    def test_send_signal_is_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = self._inner_server(monkeypatch)
        # No-op: returns None, does not raise, accepts arbitrary kwargs.
        assert server.send_signal("after_authenticate_client", client="c", grant="g") is None
