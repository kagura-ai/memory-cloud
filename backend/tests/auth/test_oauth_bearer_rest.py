"""Tests for OAuth Bearer support on REST /api/v1/* endpoints (Issue #649).

Covers the dependency-layer behavior the issue locks down:

- ``verify_oauth_bearer_token`` + ``is_oauth_bearer_token`` helpers in
  ``auth.oauth2_bearer``.
- Method → scope mapping (``_required_scope_for_method``) and membership
  test (``_scope_granted``) in ``auth.dependencies``.
- ``get_user_from_api_key_or_session`` priority-0 OAuth branch:
  insufficient-scope 403 with RFC 6750 ``WWW-Authenticate`` header,
  invalid-token 401, ``kagura_*`` API-key fallthrough unchanged.
- ``require_session_auth`` rejecting OAuth Bearer with 403 (carrying
  the same #252 intent forward to OAuth).
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from auth.dependencies import (  # noqa: E402
    _required_scope_for_method,
    _scope_granted,
    get_user_from_api_key_or_session,
    require_session_auth,
)
from auth.oauth2_bearer import is_oauth_bearer_token  # noqa: E402

# ---------------------------------------------------------------------------
# Pure helpers — no DB, no FastAPI
# ---------------------------------------------------------------------------


class TestIsOAuthBearerToken:
    def test_kagura_prefix_is_not_oauth(self):
        assert is_oauth_bearer_token("kagura_abc123") is False

    def test_random_token_is_oauth(self):
        assert is_oauth_bearer_token("A" * 43) is True

    def test_empty_string_is_not_oauth(self):
        assert is_oauth_bearer_token("") is False


class TestRequiredScopeForMethod:
    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
    def test_read_methods_map_to_memory_read(self, method):
        assert _required_scope_for_method(method) == "memory:read"

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_write_methods_map_to_memory_write(self, method):
        assert _required_scope_for_method(method) == "memory:write"

    def test_lowercase_method_is_normalized(self):
        assert _required_scope_for_method("get") == "memory:read"
        assert _required_scope_for_method("post") == "memory:write"

    def test_unknown_method_defaults_to_memory_write(self):
        # Fail-closed: an unrecognized verb gets the stricter scope so a
        # future HTTP method (TRACE / CONNECT / custom) cannot accidentally
        # bypass enforcement.
        assert _required_scope_for_method("EXTEND") == "memory:write"


class TestScopeGranted:
    def test_required_scope_present(self):
        assert _scope_granted("memory:read memory:write", "memory:read") is True

    def test_required_scope_absent(self):
        assert _scope_granted("memory:read", "memory:write") is False

    def test_none_granted_is_false(self):
        assert _scope_granted(None, "memory:read") is False

    def test_empty_granted_is_false(self):
        assert _scope_granted("", "memory:read") is False

    def test_no_substring_partial_match(self):
        # Membership is per-token, not substring — ``memory:writeable``
        # must NOT satisfy ``memory:write``.
        assert _scope_granted("memory:writeable", "memory:write") is False


# ---------------------------------------------------------------------------
# get_user_from_api_key_or_session — OAuth priority-0 branch
# ---------------------------------------------------------------------------


@pytest.fixture
def app_with_oauth_route(monkeypatch):
    """Mount a single test route protected by ``get_user_from_api_key_or_session``.

    The caller has no workspace, so no plan with REST calls: the request limits
    are left out here (``tests/integration/test_request_limits_db.py``).
    """
    monkeypatch.setattr("auth.dependencies.limit_bearer_request", AsyncMock())
    app = FastAPI()

    from fastapi import Depends

    @app.get("/_t/read")
    async def read_route(user: dict = Depends(get_user_from_api_key_or_session)):
        return {"user_id": user["user_id"], "oauth_scope": user.get("oauth_scope")}

    @app.post("/_t/write")
    async def write_route(user: dict = Depends(get_user_from_api_key_or_session)):
        return {"user_id": user["user_id"], "oauth_scope": user.get("oauth_scope")}

    @app.delete("/_t/delete")
    async def delete_route(user: dict = Depends(get_user_from_api_key_or_session)):
        return {"user_id": user["user_id"], "oauth_scope": user.get("oauth_scope")}

    return app


class TestOAuthBranchInDependency:
    def test_valid_oauth_with_read_scope_passes_get(self, app_with_oauth_route):
        with (
            patch(
                "auth.dependencies.verify_oauth_bearer_token",
                new=AsyncMock(return_value=("user-oauth-123", "memory:read memory:write")),
            ),
            patch(
                "auth.dependencies._get_user_workspace_id",
                new=AsyncMock(return_value=None),
            ),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.get("/_t/read", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["user_id"] == "user-oauth-123"
            assert body["oauth_scope"] == "memory:read memory:write"

    def test_valid_oauth_with_write_scope_passes_post(self, app_with_oauth_route):
        with (
            patch(
                "auth.dependencies.verify_oauth_bearer_token",
                new=AsyncMock(return_value=("user-oauth-123", "memory:write")),
            ),
            patch(
                "auth.dependencies._get_user_workspace_id",
                new=AsyncMock(return_value=None),
            ),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.post("/_t/write", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 200

    def test_read_only_token_on_post_returns_403_with_www_authenticate(self, app_with_oauth_route):
        with patch(
            "auth.dependencies.verify_oauth_bearer_token",
            new=AsyncMock(return_value=("user-oauth-123", "memory:read")),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.post("/_t/write", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 403
            assert "insufficient_scope" in resp.headers.get("www-authenticate", "")
            assert 'scope="memory:write"' in resp.headers.get("www-authenticate", "")

    def test_read_only_token_on_delete_returns_403(self, app_with_oauth_route):
        with patch(
            "auth.dependencies.verify_oauth_bearer_token",
            new=AsyncMock(return_value=("user-oauth-123", "memory:read")),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.delete("/_t/delete", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 403
            assert "insufficient_scope" in resp.headers.get("www-authenticate", "")

    def test_invalid_or_expired_oauth_returns_401(self, app_with_oauth_route):
        with patch(
            "auth.dependencies.verify_oauth_bearer_token",
            new=AsyncMock(return_value=None),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.get("/_t/read", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 401

    def test_kagura_prefix_bypasses_oauth_path(self, app_with_oauth_route):
        """Tokens starting with ``kagura_`` MUST NOT trigger the OAuth verifier.

        Verified via the verifier's mock: if the OAuth path is wrongly
        taken, the mock is invoked. We assert it is NOT called even
        when the API-key path itself rejects the token below. The
        ``APIKeyManager.verify_key`` patch short-circuits the DB lookup
        so the test does not require a live postgres.
        """
        oauth_mock = AsyncMock(return_value=None)
        api_key_manager_mock = AsyncMock(return_value=None)
        with (
            patch("auth.dependencies.verify_oauth_bearer_token", new=oauth_mock),
            patch("auth.api_keys.APIKeyManager.verify_key", new=api_key_manager_mock),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.get("/_t/read", headers={"Authorization": "Bearer kagura_doesnotexist"})
            # API-key path will 401 because the mock returns None, but
            # the contract we're verifying is that the OAuth verifier
            # is never reached.
            assert resp.status_code == 401
            oauth_mock.assert_not_called()
            api_key_manager_mock.assert_called_once()

    def test_no_scope_token_cannot_read(self, app_with_oauth_route):
        """A token with NULL ``scope`` (legacy / non-CLI issuance) fails closed."""
        with patch(
            "auth.dependencies.verify_oauth_bearer_token",
            new=AsyncMock(return_value=("user-oauth-123", None)),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.get("/_t/read", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 403


# ---------------------------------------------------------------------------
# require_session_auth — Web UI-only routes reject OAuth Bearer
# ---------------------------------------------------------------------------


@pytest.fixture
def app_with_session_only_route():
    app = FastAPI()
    from fastapi import Depends

    @app.get("/_t/web_ui")
    async def web_ui_route(user: dict = Depends(require_session_auth)):
        return {"user_id": user["user_id"]}

    return app


class TestRequireSessionAuthRejectsOAuth:
    def test_oauth_bearer_rejected_with_403(self, app_with_session_only_route):
        client = TestClient(app_with_session_only_route)
        resp = client.get(
            "/_t/web_ui",
            headers={"Authorization": "Bearer randomoauth"},
        )
        assert resp.status_code == 403
        # Message must mention both kinds so SDK error surfaces don't
        # mislead users into thinking only API keys are blocked.
        # NOTE: this test mounts `require_session_auth` on a bare FastAPI() app
        # (no app-level handlers), so the raw `{detail}` shape applies here —
        # the #992 global StarletteHTTPException reshape only runs on the real
        # api.main.app, not on these isolated dependency-unit harnesses.
        assert "OAuth" in resp.json()["detail"] or "Bearer" in resp.json()["detail"]

    def test_kagura_api_key_still_rejected_with_403(self, app_with_session_only_route):
        client = TestClient(app_with_session_only_route)
        resp = client.get(
            "/_t/web_ui",
            headers={"Authorization": "Bearer kagura_anykey"},
        )
        assert resp.status_code == 403

    @pytest.mark.parametrize("token", ["kagura_anykey", "randomoauth"], ids=["api_key", "oauth"])
    def test_message_survives_sdk_sanitizers(self, app_with_session_only_route, token):
        # Both SDKs drop a message containing any of these (#1719) and
        # show an owner-API-key hint, which is wrong for session-only routes.
        resp = TestClient(app_with_session_only_route).get(
            "/_t/web_ui", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 403
        assert "www-authenticate" not in resp.headers
        detail = resp.json()["detail"].lower()
        for marker in ("bearer", "authorization", "api_key="):
            assert marker not in detail


# ---------------------------------------------------------------------------
# MCP verify_oauth2_token shim — relocation regression guard
# ---------------------------------------------------------------------------


class TestMCPOAuth2TokenShim:
    """``mcp_server.auth._verify_oauth2_token`` reads the token through the
    shared lookup (``auth.oauth2_bearer.find_active_oauth_token``, Issue
    #649) and returns what MCP needs from it: the user, the scope for the
    ``tools/call`` scope check and the RFC 8707 resource for the audience
    check (#1686).
    """

    @pytest.mark.asyncio
    async def test_shim_returns_user_scope_and_resource(self):
        from mcp_server.auth import OAuthGrant, _verify_oauth2_token

        row = MagicMock(
            user_id="user-mcp-xyz",
            scope="memory:read",
            resource=None,
            client_id="client-1",
            grant_id=None,
        )
        with patch(
            "auth.oauth2_bearer.find_active_oauth_token",
            new=AsyncMock(return_value=row),
        ):
            result = await _verify_oauth2_token("randomtok", host_profile="default")
            assert result == OAuthGrant("user-mcp-xyz", "memory:read", None, client_id="client-1")

    @pytest.mark.asyncio
    async def test_shim_returns_none_on_invalid(self):
        from mcp_server.auth import _verify_oauth2_token

        with patch(
            "auth.oauth2_bearer.find_active_oauth_token",
            new=AsyncMock(return_value=None),
        ):
            result = await _verify_oauth2_token("randomtok", host_profile="default")
            assert result is None


class TestSharedLookup:
    """REST's ``verify_oauth_bearer_token`` and MCP read the same lookup."""

    @staticmethod
    def _db_returning(row):
        result = MagicMock()
        result.scalar_one_or_none.return_value = row
        db = AsyncMock()
        db.execute = AsyncMock(return_value=result)
        return db

    @staticmethod
    def _row(*, revoked=False, expired=False):
        row = MagicMock(user_id="u-1", scope="memory:read", resource="https://x/mcp")
        row.is_revoked.return_value = revoked
        row.is_expired.return_value = expired
        return row

    @pytest.mark.asyncio
    async def test_active_token_row_and_rest_pair(self):
        from auth.oauth2_bearer import find_active_oauth_token, verify_oauth_bearer_token

        row = self._row()
        assert (
            await find_active_oauth_token("tok", self._db_returning(row), host_profile="default")
            is row
        )
        assert await verify_oauth_bearer_token("tok", self._db_returning(row)) == (
            "u-1",
            "memory:read",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [{"revoked": True}, {"expired": True}])
    async def test_revoked_or_expired_token_is_none(self, state):
        from auth.oauth2_bearer import find_active_oauth_token, verify_oauth_bearer_token

        row = self._row(**state)
        assert (
            await find_active_oauth_token("tok", self._db_returning(row), host_profile="default")
            is None
        )
        assert await verify_oauth_bearer_token("tok", self._db_returning(row)) is None


# ---------------------------------------------------------------------------
# DB failure → 503 DB-002 (#1981; same contract as MCP, #1742)
# ---------------------------------------------------------------------------


class TestOAuthLookupDBFailure:
    """#1981: a failed token lookup propagates instead of reading as an
    invalid token. The app-wide handlers (``api.main``) turn it into
    503 ``DB-002`` with ``details.reason`` and ``Retry-After``, so a REST
    client retries rather than discarding its token and re-authorizing.
    MCP already got this contract in #1742; REST now shares it.
    """

    @pytest.mark.asyncio
    async def test_pool_timeout_propagates(self):
        from auth.oauth2_bearer import verify_oauth_bearer_token

        failing_db = AsyncMock()
        failing_db.execute = AsyncMock(side_effect=PoolTimeoutError("QueuePool limit reached"))

        with pytest.raises(PoolTimeoutError):
            await verify_oauth_bearer_token("randomtok", failing_db)

    @pytest.mark.asyncio
    async def test_operational_error_propagates(self):
        from sqlalchemy.exc import OperationalError

        from auth.oauth2_bearer import verify_oauth_bearer_token

        failing_db = AsyncMock()
        failing_db.execute = AsyncMock(
            side_effect=OperationalError("statement", {}, Exception("down"))
        )

        with pytest.raises(OperationalError):
            await verify_oauth_bearer_token("randomtok", failing_db)

    @pytest.mark.asyncio
    async def test_connection_refused_propagates(self):
        """asyncpg's bare OSError (not a SQLAlchemyError) propagates too."""
        from auth.oauth2_bearer import verify_oauth_bearer_token

        failing_db = AsyncMock()
        failing_db.execute = AsyncMock(side_effect=ConnectionRefusedError("db down"))

        with pytest.raises(ConnectionRefusedError):
            await verify_oauth_bearer_token("randomtok", failing_db)

    @pytest.mark.parametrize(
        ("exc", "reason"),
        [
            pytest.param(
                PoolTimeoutError("QueuePool limit reached"), "pool_exhausted", id="pool-timeout"
            ),
            pytest.param(
                ConnectionRefusedError("db down"), "connection_refused", id="connection-refused"
            ),
        ],
    )
    def test_db_failure_in_dependency_returns_503_db_002(self, app_with_oauth_route, exc, reason):
        """End-to-end through the real lookup: the request session's
        ``execute`` fails inside ``find_active_oauth_token``, the error leaves
        the auth dependency and the app-wide handler for that lane answers
        503 DB-002 with ``details.reason`` and ``Retry-After``. Both lanes:
        SQLAlchemy's pool timeout and asyncpg's bare ConnectionRefusedError."""
        from sqlalchemy.exc import SQLAlchemyError

        from api.main import app as real_app
        from api.main import connection_error_handler, sqlalchemy_exception_handler
        from db.base import get_db

        # The probe app carries the same handlers the real app registers.
        assert real_app.exception_handlers[SQLAlchemyError] is sqlalchemy_exception_handler
        assert real_app.exception_handlers[ConnectionRefusedError] is connection_error_handler
        app_with_oauth_route.add_exception_handler(SQLAlchemyError, sqlalchemy_exception_handler)
        app_with_oauth_route.add_exception_handler(ConnectionRefusedError, connection_error_handler)

        failing_db = AsyncMock()
        failing_db.execute = AsyncMock(side_effect=exc)

        async def _failing_get_db():
            yield failing_db

        app_with_oauth_route.dependency_overrides[get_db] = _failing_get_db
        try:
            client = TestClient(app_with_oauth_route)
            resp = client.get("/_t/read", headers={"Authorization": "Bearer randomtok"})
        finally:
            app_with_oauth_route.dependency_overrides.clear()

        assert resp.status_code == 503
        body = resp.json()
        assert body["error"] == "DB-002"
        assert body["details"]["reason"] == reason
        assert resp.headers["Retry-After"] == "5"
        assert "www-authenticate" not in {k.lower() for k in resp.headers}
        failing_db.execute.assert_awaited_once()

    def test_unknown_token_still_returns_401(self, app_with_oauth_route):
        """``None`` from the verifier still means "no such token" -> 401."""
        with patch(
            "auth.dependencies.verify_oauth_bearer_token",
            new=AsyncMock(return_value=None),
        ):
            client = TestClient(app_with_oauth_route)
            resp = client.get("/_t/read", headers={"Authorization": "Bearer randomtok"})
            assert resp.status_code == 401


@pytest.mark.parametrize("credential", ["OAuthSecretSentinel1234567890", "sha256$" + "c" * 64])
def test_rejected_oauth_credential_logs_no_raw_or_digest_prefix(app_with_oauth_route, credential):
    from structlog.testing import capture_logs

    with patch("auth.dependencies.verify_oauth_bearer_token", new=AsyncMock(return_value=None)):
        with capture_logs() as entries:
            response = TestClient(app_with_oauth_route).get(
                "/_t/read", headers={"Authorization": f"Bearer {credential}"}
            )
    assert response.status_code == 401
    rejected = [entry for entry in entries if entry.get("event") == "invalid_oauth_bearer_attempt"]
    assert len(rejected) == 1
    assert rejected[0]["log_level"] == "warning"
    assert credential[:8] not in repr(entries)
    assert "token_prefix" not in rejected[0]


@pytest.mark.parametrize(
    "credential", ["OAuthSecretSentinel1234567890", "sha256$" + "c" * 64, "kagura_test_key"]
)
def test_session_only_rejection_never_logs_oauth_prefix(app_with_session_only_route, credential):
    from structlog.testing import capture_logs

    with capture_logs() as entries:
        response = TestClient(app_with_session_only_route).get(
            "/_t/web_ui", headers={"Authorization": f"Bearer {credential}"}
        )
    assert response.status_code == 403
    rejected = [entry for entry in entries if entry.get("event") == "api_key_rejected_for_web_ui"]
    assert len(rejected) == 1
    if credential.startswith("kagura_"):
        assert rejected[0]["token_kind"] == "api_key"
        assert rejected[0]["token_prefix"] == credential[:8]
    else:
        assert rejected[0]["token_kind"] == "oauth"
        assert credential[:8] not in repr(entries)
        assert "token_prefix" not in rejected[0]
