"""Authorization code and refresh grants end to end (#1686).

Drives ``GET /authorize`` → consent ``POST /authorize`` → ``POST /token`` →
refresh through the real Authlib server against an in-memory SQLite database
holding the OAuth tables (the pattern of ``test_device_code_endpoints.py``),
and pins the authorization server rules:

- the token endpoint logs the grant type and parameter names, never values;
- a request refused before consent gets an error page, not a redirect;
- PKCE accepts ``S256`` only, and a public client must send a challenge;
- the granted scope is requested ∩ registered ∩ advertised, or the registered
  scope when that leaves no ``memory:*`` scope;
- the authorization request's ``resource`` travels with the code and becomes
  the token's audience, stored as the published MCP resource; refresh keeps
  it; another resource is ``invalid_target``;
- a code is exchanged once.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import secrets
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import pytest  # noqa: E402
from authlib.oauth2.rfc7636 import create_s256_code_challenge  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from structlog.testing import capture_logs  # noqa: E402

from api.main import app  # noqa: E402
from api.routes.oauth import _CONSENT_CSRF_DESCRIPTION  # noqa: E402
from auth.consent_csrf import consent_csrf_token  # noqa: E402
from auth.mcp_resource import SURFACE_RESOURCE_PATH  # noqa: E402
from auth.mcp_scopes import DCR_DEFAULT_SCOPE  # noqa: E402
from auth.oauth2_server import _OAuthUser  # noqa: E402
from auth.oauth_token_storage import hash_oauth_token, token_lookup_values  # noqa: E402
from config.settings import get_settings  # noqa: E402
from models.auth import (  # noqa: E402
    AuditLog,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2Token,
    OAuthTokenStorage,
    User,
    Workspace,
)
from utils.datetime import utcnow  # noqa: E402

FRONTEND = "https://memory.example.test"
MCP_RESOURCE = f"{FRONTEND}/mcp"
REDIRECT_URI = "http://127.0.0.1:53682/callback"
WORKSPACE_ID = "3f2b8c1e-5d6a-4b7c-9e0f-1a2b3c4d5e6f"
FOREIGN_RESOURCE = "https://other.example/mcp"
# The audience that names the REST API and the MCP endpoint together.
SURFACE_RESOURCE = f"{FRONTEND}{SURFACE_RESOURCE_PATH}"
PUBLIC_CLIENT = "oauth_flow_public"
NO_MEMORY_CLIENT = "oauth_flow_no_memory_scope"
LEGACY_DCR_CLIENT = "oauth_flow_dcr_claudeai"
CONFIDENTIAL_CLIENT = "oauth_flow_confidential"
CONFIDENTIAL_SECRET = "confidential-client-secret-for-the-flow-test"
USER_ID = "flow-user"
SESSION_ID = "sid-flow"


@pytest.fixture
def db_factory() -> Iterator[sessionmaker]:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for model in (
        User,
        Workspace,
        OAuth2Client,
        OAuth2AuthorizationCode,
        OAuth2Token,
        OAuthTokenStorage,
        AuditLog,  # #3164: the token's oauth_token_issued row
    ):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as state_db:
        state_db.add(OAuthTokenStorage(id=1, mode="hashed"))
        state_db.commit()
    common: dict[str, Any] = {
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    with factory() as db:
        db.add_all(
            [
                # The consenting user must exist: the consent share-locks the
                # owner's row and refuses when it is gone (#1770).
                User(
                    user_id=USER_ID,
                    email="flow-user@example.test",
                    name="Flow User",
                    role="user",
                    is_initial_admin=False,
                    auth_method="oauth",
                    auth_provider="google",
                ),
                # A DCR registration: public client, the DCR default scope.
                OAuth2Client(
                    client_id=PUBLIC_CLIENT,
                    client_secret_hash="",
                    client_name="Flow Public Client",
                    scope=DCR_DEFAULT_SCOPE,
                    token_endpoint_auth_method="none",
                    provider="claude",
                    **common,
                ),
                # An admin-managed public client registered without a memory scope.
                OAuth2Client(
                    client_id=NO_MEMORY_CLIENT,
                    client_secret_hash="",
                    client_name="Flow No Memory Scope Client",
                    scope="openid offline_access",
                    token_endpoint_auth_method="none",
                    provider="custom",
                    owner_id="admin-user",
                    **common,
                ),
                # A DCR row stored with the scope the client asked for.
                OAuth2Client(
                    client_id=LEGACY_DCR_CLIENT,
                    client_secret_hash="",
                    client_name="Flow DCR claudeai Client",
                    scope="claudeai",
                    token_endpoint_auth_method="none",
                    provider="claude",
                    **common,
                ),
                # An admin-managed confidential client that registered memory:admin.
                OAuth2Client(
                    client_id=CONFIDENTIAL_CLIENT,
                    client_secret_hash=hashlib.sha256(CONFIDENTIAL_SECRET.encode()).hexdigest(),
                    client_name="Flow Confidential Client",
                    scope="memory:read memory:write memory:admin",
                    token_endpoint_auth_method="client_secret_post",
                    provider="custom",
                    **common,
                ),
            ]
        )
        db.commit()
    yield factory
    engine.dispose()


@pytest.fixture
def api(db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    monkeypatch.setattr(get_settings(), "oauth_pkce_required", True)
    user = _OAuthUser(user_id=USER_ID, email="flow-user@example.test", session_id=SESSION_ID)
    with (
        patch("api.routes.oauth.get_sync_session", side_effect=db_factory),
        patch("api.routes.oauth.get_current_user_from_session", return_value=user),
        # The consent's browser session is still live (#1770 re-check).
        patch("auth.oauth2_server.browser_session_is_live", return_value=True),
    ):
        # Authlib refuses the OAuth endpoints over plain http.
        yield TestClient(app, base_url="https://testserver")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, create_s256_code_challenge(verifier)


def _authorize_params(
    client_id: str = PUBLIC_CLIENT,
    *,
    challenge: str | None = None,
    method: str | None = "S256",
    scope: str | None = "memory:read memory:write",
    resource: str | None = None,
    state: str = "flow-state",
) -> dict[str, str]:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "state": state,
    }
    if challenge is not None:
        params["code_challenge"] = challenge
    if method is not None:
        params["code_challenge_method"] = method
    if scope is not None:
        params["scope"] = scope
    if resource is not None:
        params["resource"] = resource
    return params


def _callback_url(response: Any) -> str:
    """The client callback URL: the 303 Location, or the interstitial's link.

    ``REDIRECT_URI`` is a loopback URI, so an approved consent answers with
    the page that shows the callback URL instead of a bare 303 (#2155).
    """
    if response.status_code == 303:
        return response.headers["location"]
    assert response.status_code == 200, response.text[:300]
    match = re.search(r'<a class="continue" id="continue" href="([^"]+)"', response.text)
    assert match, response.text[:300]
    return html.unescape(match.group(1))


def _redirect_params(response: Any) -> dict[str, str]:
    location = _callback_url(response)
    assert location.startswith(REDIRECT_URI), location
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


def _assert_error_page(response: Any, error: str) -> None:
    """The authorization request was refused before consent: page, no redirect."""
    assert response.status_code == 400, response.text[:300]
    assert "location" not in response.headers
    assert response.headers["content-type"].startswith("text/html")
    assert error in response.text
    assert 'name="confirm" value="yes"' not in response.text


def _consent_form(confirm: str = "yes", **extra: str) -> dict[str, str]:
    """The consent form body with the session's CSRF token (#2199)."""
    return {"confirm": confirm, "csrf_token": consent_csrf_token(SESSION_ID), **extra}


def _page_csrf_tokens(page: Any) -> list[str]:
    """The hidden ``csrf_token`` values the consent page renders, one per form."""
    return re.findall(r'<input type="hidden" name="csrf_token" value="([^"]*)">', page.text)


def _submit_consent(api: TestClient, params: dict[str, str]) -> Any:
    """POST the consent form directly (without loading the consent page)."""
    return api.post(
        f"/api/v1/oauth/authorize?{urlencode(params)}",
        data=_consent_form(),
        follow_redirects=False,
    )


def _consent(api: TestClient, params: dict[str, str]) -> dict[str, str]:
    """Approve on the consent page; return the redirect's query parameters."""
    page = api.get("/api/v1/oauth/authorize", params=params, follow_redirects=False)
    assert page.status_code == 200, page.text[:300]
    tokens = _page_csrf_tokens(page)
    # Both forms (deny and approve) carry the session's token.
    assert tokens == [consent_csrf_token(SESSION_ID)] * 2, tokens
    approved = api.post(
        f"/api/v1/oauth/authorize?{urlencode(params)}",
        data={"confirm": "yes", "csrf_token": tokens[1]},
        follow_redirects=False,
    )
    # A granted loopback consent shows the callback URL on a page (#2155).
    assert approved.status_code == 200, approved.text[:300]
    return _redirect_params(approved)


def _token(api: TestClient, form: dict[str, str]) -> Any:
    return api.post("/api/v1/oauth/token", data=form)


def _exchange(api: TestClient, code: str, verifier: str | None, **extra: str) -> dict[str, Any]:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": PUBLIC_CLIENT,
        **extra,
    }
    if verifier is not None:
        form["code_verifier"] = verifier
    response = _token(api, form)
    assert response.status_code == 200, response.text
    return response.json()


def _refresh(api: TestClient, refresh_token: str, **extra: str) -> Any:
    return _token(
        api,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": PUBLIC_CLIENT,
            **extra,
        },
    )


def _stored_token(db_factory: sessionmaker, access_token: str) -> OAuth2Token:
    with db_factory() as db:
        return (
            db.query(OAuth2Token)
            .filter(OAuth2Token.access_token.in_(token_lookup_values(access_token)))
            .one()
        )


def _codes(db_factory: sessionmaker) -> int:
    with db_factory() as db:
        return db.query(OAuth2AuthorizationCode).count()


def _public_tokens(api: TestClient, *, resource: str | None) -> dict[str, Any]:
    verifier, challenge = _pkce()
    redirect = _consent(api, _authorize_params(challenge=challenge, resource=resource))
    return _exchange(api, redirect["code"], verifier)


# ---------------------------------------------------------------------------
# Token-endpoint logging
# ---------------------------------------------------------------------------


class TestConsentRacingARevocation:
    """A consent whose session is gone by the time it holds the owner lock (#1770)."""

    def test_refused_consent_redirects_with_access_denied_and_stores_no_code(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier, challenge = _pkce()
        params = _authorize_params(challenge=challenge, state="after-reset")
        # The owner lock was granted only after a reset deleted the sessions.
        with patch("auth.oauth2_server.browser_session_is_live", return_value=False):
            refused = _submit_consent(api, params)

        assert refused.status_code == 303, refused.text[:300]
        redirect = _redirect_params(refused)
        assert redirect["error"] == "access_denied"
        assert redirect["state"] == "after-reset"
        assert "code" not in redirect
        with db_factory() as db:
            assert db.query(OAuth2AuthorizationCode).count() == 0

    def test_refused_consent_when_the_user_row_is_gone(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # An erasure deleted the users row inside the transaction that held
        # it; a consent that waited finds no owner and must not write a code
        # even though its session has not been swept yet.
        with db_factory() as db:
            db.query(User).filter_by(user_id=USER_ID).delete()
            db.commit()
        verifier, challenge = _pkce()
        refused = _submit_consent(api, _authorize_params(challenge=challenge))

        assert refused.status_code == 303, refused.text[:300]
        assert _redirect_params(refused)["error"] == "access_denied"
        with db_factory() as db:
            assert db.query(OAuth2AuthorizationCode).count() == 0


class TestTokenEndpointLogging:
    """No credential value reaches the logs on the code and refresh grants."""

    def test_code_and_refresh_grants_log_no_credential_values(
        self, api: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        verifier, challenge = _pkce()
        with capture_logs() as events:
            public = _consent(api, _authorize_params(challenge=challenge, resource=MCP_RESOURCE))
            first = _exchange(api, public["code"], verifier, resource=MCP_RESOURCE)
            refreshed = _refresh(api, first["refresh_token"], resource=MCP_RESOURCE)
            assert refreshed.status_code == 200, refreshed.text

            confidential = _consent(
                api, _authorize_params(CONFIDENTIAL_CLIENT, method=None, scope=None)
            )
            confidential_tokens = _token(
                api,
                {
                    "grant_type": "authorization_code",
                    "code": confidential["code"],
                    "redirect_uri": REDIRECT_URI,
                    "client_id": CONFIDENTIAL_CLIENT,
                    "client_secret": CONFIDENTIAL_SECRET,
                },
            )
            assert confidential_tokens.status_code == 200, confidential_tokens.text

        secret_values = {
            "authorization code": public["code"],
            "confidential authorization code": confidential["code"],
            "code_verifier": verifier,
            "access token": first["access_token"],
            "refresh token": first["refresh_token"],
            "refreshed access token": refreshed.json()["access_token"],
            "refreshed refresh token": refreshed.json()["refresh_token"],
            "client secret": CONFIDENTIAL_SECRET,
            "confidential access token": confidential_tokens.json()["access_token"],
        }
        logged = [repr(event) for event in events] + [
            f"{record.getMessage()} {record.args!r}" for record in caplog.records
        ]
        assert logged, "expected the flow to log"
        for name, value in secret_values.items():
            assert not any(value in line for line in logged), f"{name} found in a log record"

        token_requests = [event for event in events if event["event"] == "token_request"]
        assert [event["grant_type"] for event in token_requests] == [
            "authorization_code",
            "refresh_token",
            "authorization_code",
        ]
        assert token_requests[0]["params"] == [
            "client_id",
            "code",
            "code_verifier",
            "grant_type",
            "redirect_uri",
            "resource",
        ]

    def test_authlib_loggers_stay_at_info_under_a_debug_root(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Authlib logs issued token dicts at DEBUG only.
        caplog.set_level(logging.DEBUG)
        grant_logger = logging.getLogger("authlib.oauth2.rfc6749.grants.authorization_code")
        assert not grant_logger.isEnabledFor(logging.DEBUG)


# ---------------------------------------------------------------------------
# PKCE: S256 only
# ---------------------------------------------------------------------------


class TestPkceS256Only:
    def test_plain_method_is_refused_before_consent(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier = secrets.token_urlsafe(48)
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=verifier, method="plain"),
            follow_redirects=False,
        )

        _assert_error_page(response, "invalid_request")
        assert "S256" in response.text
        assert _codes(db_factory) == 0

    def test_plain_method_is_refused_at_consent_submission(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier = secrets.token_urlsafe(48)
        response = _submit_consent(api, _authorize_params(challenge=verifier, method="plain"))

        assert response.status_code == 303
        redirect = _redirect_params(response)
        assert redirect["error"] == "invalid_request"
        assert "code" not in redirect
        assert _codes(db_factory) == 0

    def test_challenge_without_method_is_refused(self, api: TestClient) -> None:
        # An omitted method means plain (RFC 7636 §4.3).
        _, challenge = _pkce()
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, method=None),
            follow_redirects=False,
        )

        _assert_error_page(response, "invalid_request")

    def test_public_client_without_challenge_is_refused(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(method=None),
            follow_redirects=False,
        )

        _assert_error_page(response, "invalid_request")
        assert "code_challenge" in response.text
        assert _codes(db_factory) == 0

    def test_public_client_without_challenge_is_refused_at_consent_submission(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        response = _submit_consent(api, _authorize_params(method=None))

        assert response.status_code == 303
        assert _redirect_params(response)["error"] == "invalid_request"
        assert _codes(db_factory) == 0

    def test_confidential_client_without_challenge_is_served(self, api: TestClient) -> None:
        redirect = _consent(api, _authorize_params(CONFIDENTIAL_CLIENT, method=None))
        assert redirect["code"]

    def test_code_stored_with_plain_method_is_not_exchanged(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier = secrets.token_urlsafe(48)
        with db_factory() as db:
            db.add(
                OAuth2AuthorizationCode(
                    code="plain-method-code",
                    client_id=PUBLIC_CLIENT,
                    user_id=USER_ID,
                    redirect_uri=REDIRECT_URI,
                    scope="memory:read",
                    code_challenge=verifier,
                    code_challenge_method="plain",
                    auth_time=utcnow(),
                    expires_at=utcnow() + timedelta(seconds=600),
                )
            )
            db.commit()

        response = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": "plain-method-code",
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"

    def test_s256_exchange_requires_the_matching_verifier(self, api: TestClient) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge))
        wrong = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": redirect["code"],
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": secrets.token_urlsafe(48),
            },
        )
        assert wrong.status_code == 400
        assert wrong.json()["error"] == "invalid_grant"

        assert _exchange(api, redirect["code"], verifier)["access_token"]


# ---------------------------------------------------------------------------
# Scope at /authorize
# ---------------------------------------------------------------------------


class TestGrantedScope:
    def test_undefined_scope_is_dropped(self, api: TestClient) -> None:
        tokens = _public_tokens_with_scope(api, "memory:read memory:write undefined:scope")
        assert tokens["scope"] == "memory:read memory:write"

    def test_admin_is_not_granted_to_a_client_that_did_not_register_it(
        self, api: TestClient
    ) -> None:
        tokens = _public_tokens_with_scope(api, "memory:read memory:admin")
        assert tokens["scope"] == "memory:read"

    def test_admin_is_granted_to_a_client_that_registered_it(self, api: TestClient) -> None:
        redirect = _consent(
            api,
            _authorize_params(CONFIDENTIAL_CLIENT, method=None, scope="memory:read memory:admin"),
        )
        response = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": redirect["code"],
                "redirect_uri": REDIRECT_URI,
                "client_id": CONFIDENTIAL_CLIENT,
                "client_secret": CONFIDENTIAL_SECRET,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["scope"] == "memory:read memory:admin"

    def test_request_without_scope_gets_the_registered_scope(self, api: TestClient) -> None:
        tokens = _public_tokens_with_scope(api, None)
        assert tokens["scope"] == DCR_DEFAULT_SCOPE

    @pytest.mark.parametrize(
        "scope",
        ["claudeai", "openid offline_access", "", "memory:admin undefined:scope"],
    )
    def test_no_memory_scope_requested_gets_the_registered_scope(
        self, api: TestClient, scope: str
    ) -> None:
        tokens = _public_tokens_with_scope(api, scope)
        assert tokens["scope"] == DCR_DEFAULT_SCOPE

    def test_client_registered_without_memory_scope_gets_an_error_page(
        self, api: TestClient
    ) -> None:
        _, challenge = _pkce()
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(NO_MEMORY_CLIENT, challenge=challenge, scope="openid"),
            follow_redirects=False,
        )

        _assert_error_page(response, "invalid_scope")

    def test_consent_submission_checks_the_scope_again(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        _, challenge = _pkce()
        response = _submit_consent(
            api, _authorize_params(NO_MEMORY_CLIENT, challenge=challenge, scope="openid")
        )

        assert response.status_code == 303
        redirect = _redirect_params(response)
        assert redirect["error"] == "invalid_scope"
        assert redirect["state"] == "flow-state"
        assert _codes(db_factory) == 0

    def test_consent_submission_grants_only_the_granted_scope(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # A consent POST that did not come from the page asks for memory:admin,
        # which the public client did not register.
        verifier, challenge = _pkce()
        response = _submit_consent(
            api,
            _authorize_params(challenge=challenge, scope="memory:read memory:admin"),
        )
        code = _redirect_params(response)["code"]
        with db_factory() as db:
            assert db.query(OAuth2AuthorizationCode).filter_by(code=code).one().scope == (
                "memory:read"
            )

        assert _exchange(api, code, verifier)["scope"] == "memory:read"

    def test_consent_page_for_a_request_without_memory_scope(self, api: TestClient) -> None:
        _, challenge = _pkce()
        page = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, scope="claudeai"),
            headers={"Accept-Language": "en"},
        )

        assert page.status_code == 200
        for line in ("Read your memories", "Write new memories", "Delete memories"):
            assert line in page.text
        assert "Manage your memory cloud" not in page.text

    def test_consent_page_lists_the_granted_permissions(self, api: TestClient) -> None:
        _, challenge = _pkce()
        page = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, scope="memory:read memory:admin"),
            headers={"Accept-Language": "en"},
        )

        assert page.status_code == 200
        assert "Read your memories" in page.text
        assert "Write new memories" not in page.text
        assert "Manage your memory cloud" not in page.text

    def test_consent_page_for_the_registered_scope(self, api: TestClient) -> None:
        _, challenge = _pkce()
        page = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, scope=None),
            headers={"Accept-Language": "en"},
        )

        assert page.status_code == 200
        for line in ("Read your memories", "Write new memories", "Delete memories"):
            assert line in page.text
        assert "Manage your memory cloud" not in page.text

    def test_refresh_cannot_widen_the_scope(self, api: TestClient) -> None:
        tokens = _public_tokens_with_scope(api, "memory:read")
        response = _refresh(api, tokens["refresh_token"], scope="memory:read memory:write")
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_scope"


def _public_tokens_with_scope(api: TestClient, scope: str | None) -> dict[str, Any]:
    verifier, challenge = _pkce()
    redirect = _consent(api, _authorize_params(challenge=challenge, scope=scope))
    return _exchange(api, redirect["code"], verifier)


# ---------------------------------------------------------------------------
# resource (RFC 8707)
# ---------------------------------------------------------------------------


class TestResourceBinding:
    def test_authorization_resource_becomes_the_audience(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # The token request does not repeat ``resource``.
        tokens = _public_tokens(api, resource=MCP_RESOURCE)
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE

    def test_trailing_slash_names_the_same_resource(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(
            api, _authorize_params(challenge=challenge, resource=f"{MCP_RESOURCE}/")
        )
        tokens = _exchange(api, redirect["code"], verifier, resource=MCP_RESOURCE)
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE

    def test_token_request_resource_sets_the_audience(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge))
        tokens = _exchange(api, redirect["code"], verifier, resource=f"{MCP_RESOURCE}/")
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE

    def test_no_resource_anywhere_issues_no_audience(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        assert _stored_token(db_factory, tokens["access_token"]).resource is None

    def test_foreign_resource_is_refused_at_authorization(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        _, challenge = _pkce()
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, resource=FOREIGN_RESOURCE),
            follow_redirects=False,
        )

        _assert_error_page(response, "invalid_target")
        assert _codes(db_factory) == 0

    def test_foreign_resource_is_refused_at_consent_submission(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge, resource="https://other.example/mcp")
        response = api.post(
            f"/api/v1/oauth/authorize?{urlencode(params)}",
            data=_consent_form(),
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert _redirect_params(response)["error"] == "invalid_target"
        assert _codes(db_factory) == 0

    def test_foreign_resource_at_the_token_endpoint(self, api: TestClient) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge, resource=MCP_RESOURCE))
        refused = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": redirect["code"],
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
                "resource": "https://other.example/mcp",
            },
        )
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_target"

        # The refused request did not consume the code.
        assert _exchange(api, redirect["code"], verifier)["access_token"]

    def test_token_resource_differing_from_the_code_is_invalid_target(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier, challenge = _pkce()
        with db_factory() as db:
            db.add(
                OAuth2AuthorizationCode(
                    code="other-resource-code",
                    client_id=PUBLIC_CLIENT,
                    user_id=USER_ID,
                    redirect_uri=REDIRECT_URI,
                    scope="memory:read",
                    code_challenge=challenge,
                    code_challenge_method="S256",
                    resource="https://other.example/mcp",
                    auth_time=utcnow(),
                    expires_at=utcnow() + timedelta(seconds=600),
                )
            )
            db.commit()

        response = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": "other-resource-code",
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE,
            },
        )

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_target"

    def test_refresh_keeps_the_audience(self, api: TestClient, db_factory: sessionmaker) -> None:
        tokens = _public_tokens(api, resource=MCP_RESOURCE)
        refreshed = _refresh(api, tokens["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        stored = _stored_token(db_factory, refreshed.json()["access_token"])
        assert stored.resource == MCP_RESOURCE

    def test_refresh_with_another_resource_is_invalid_target(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=MCP_RESOURCE)
        with db_factory() as db:
            row = (
                db.query(OAuth2Token)
                .filter(OAuth2Token.access_token.in_(token_lookup_values(tokens["access_token"])))
                .one()
            )
            row.resource = "https://other.example/mcp"
            db.commit()

        response = _refresh(api, tokens["refresh_token"], resource=MCP_RESOURCE)

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_target"

    def test_refresh_with_a_foreign_resource_is_invalid_target(self, api: TestClient) -> None:
        tokens = _public_tokens(api, resource=MCP_RESOURCE)
        response = _refresh(api, tokens["refresh_token"], resource="https://other.example/mcp")
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_target"

    def test_refresh_of_a_token_without_audience(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        unchanged = _refresh(api, tokens["refresh_token"])
        assert unchanged.status_code == 200, unchanged.text
        assert _stored_token(db_factory, unchanged.json()["access_token"]).resource is None

        # Naming this server's MCP resource narrows the new token to it.
        narrowed = _refresh(api, unchanged.json()["refresh_token"], resource=MCP_RESOURCE)
        assert narrowed.status_code == 200, narrowed.text
        stored = _stored_token(db_factory, narrowed.json()["access_token"])
        assert stored.resource == MCP_RESOURCE


def _token_rows(db_factory: sessionmaker) -> list[tuple[int, str | None, bool]]:
    """``(id, resource, revoked)`` of every token row, in id order."""
    with db_factory() as db:
        rows = db.query(OAuth2Token).order_by(OAuth2Token.id).all()
        return [(row.id, row.resource, bool(row.revoked)) for row in rows]


def _bind(db_factory: sessionmaker, access_token: str, resource: str) -> None:
    """Store ``resource`` on the row of ``access_token``, as a later version would."""
    with db_factory() as db:
        row = (
            db.query(OAuth2Token)
            .filter(OAuth2Token.access_token.in_(token_lookup_values(access_token)))
            .one()
        )
        row.resource = resource
        db.commit()


_SURFACE_FORMS = pytest.mark.parametrize(
    "resource",
    [SURFACE_RESOURCE, f"HTTPS://Memory.Example.Test:443{SURFACE_RESOURCE_PATH}"],
    ids=["as-built", "other-spelling"],
)


class TestSurfaceAudienceCannotBeRequested:
    """A request naming the surface value is ``invalid_target`` and writes nothing."""

    @_SURFACE_FORMS
    def test_authorization_request(
        self, api: TestClient, db_factory: sessionmaker, resource: str
    ) -> None:
        _, challenge = _pkce()
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, resource=resource),
            follow_redirects=False,
        )

        _assert_error_page(response, "invalid_target")
        assert _codes(db_factory) == 0

    @_SURFACE_FORMS
    def test_consent_submission(
        self, api: TestClient, db_factory: sessionmaker, resource: str
    ) -> None:
        _, challenge = _pkce()
        response = _submit_consent(api, _authorize_params(challenge=challenge, resource=resource))

        assert response.status_code == 303
        assert _redirect_params(response)["error"] == "invalid_target"
        assert _codes(db_factory) == 0

    @pytest.mark.parametrize("code_resource", [None, MCP_RESOURCE], ids=["unbound", "mcp"])
    @_SURFACE_FORMS
    def test_code_exchange(
        self,
        api: TestClient,
        db_factory: sessionmaker,
        resource: str,
        code_resource: str | None,
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge, resource=code_resource))

        refused = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": redirect["code"],
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
                "resource": resource,
            },
        )

        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_target"
        assert _token_rows(db_factory) == []
        # The refused request did not consume the code.
        assert _codes(db_factory) == 1
        tokens = _exchange(api, redirect["code"], verifier)
        assert _stored_token(db_factory, tokens["access_token"]).resource == code_resource

    @pytest.mark.parametrize("bound", [None, MCP_RESOURCE], ids=["unbound", "mcp"])
    @_SURFACE_FORMS
    def test_refresh(
        self, api: TestClient, db_factory: sessionmaker, resource: str, bound: str | None
    ) -> None:
        tokens = _public_tokens(api, resource=bound)
        before = _token_rows(db_factory)

        refused = _refresh(api, tokens["refresh_token"], resource=resource)

        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_target"
        assert _token_rows(db_factory) == before
        # The refresh token was not consumed.
        refreshed = _refresh(api, tokens["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        assert _stored_token(db_factory, refreshed.json()["access_token"]).resource == bound

    def test_no_row_holds_the_surface_value_after_the_flows(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        for resource in (None, MCP_RESOURCE):
            tokens = _public_tokens(api, resource=resource)
            _refresh(api, tokens["refresh_token"], resource=SURFACE_RESOURCE)
            assert _refresh(api, tokens["refresh_token"]).status_code == 200

        with db_factory() as db:
            stored = {row.resource for row in db.query(OAuth2Token).all()}
            stored |= {row.resource for row in db.query(OAuth2AuthorizationCode).all()}
        assert stored == {None, MCP_RESOURCE}


class TestSurfaceAudienceForListedClients:
    """#3360: a listed client's token without an audience is moved at refresh."""

    @pytest.fixture(autouse=True)
    def _listed(self, api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self._list(monkeypatch, PUBLIC_CLIENT)

    @staticmethod
    def _list(monkeypatch: pytest.MonkeyPatch, *client_ids: str) -> None:
        monkeypatch.setattr(get_settings(), "oauth_surface_audience_clients", ",".join(client_ids))

    @staticmethod
    def _refreshed(api: TestClient, tokens: dict[str, Any], **extra: str) -> dict[str, Any]:
        response = _refresh(api, tokens["refresh_token"], **extra)
        assert response.status_code == 200, response.text
        return response.json()

    def test_an_unbound_token_is_bound_and_stays_bound(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # The code exchange itself assigns nothing.
        tokens = _public_tokens(api, resource=None)
        assert _stored_token(db_factory, tokens["access_token"]).resource is None

        first = self._refreshed(api, tokens)
        second = self._refreshed(api, first)

        assert first["scope"] == second["scope"] == tokens["scope"]
        # The refreshed row is not rewritten; each new row carries the value.
        assert [row[1] for row in _token_rows(db_factory)] == [
            None,
            SURFACE_RESOURCE,
            SURFACE_RESOURCE,
        ]

    def test_an_empty_stored_audience_counts_as_none(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        _bind(db_factory, tokens["access_token"], "")
        refreshed = self._refreshed(api, tokens, resource="")
        assert _stored_token(db_factory, refreshed["access_token"]).resource == SURFACE_RESOURCE

    def test_a_client_that_is_not_listed_stays_unbound(
        self, api: TestClient, db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._list(monkeypatch, LEGACY_DCR_CLIENT, CONFIDENTIAL_CLIENT)
        self._refreshed(api, _public_tokens(api, resource=None))
        assert [row[1] for row in _token_rows(db_factory)] == [None, None]

    @pytest.mark.parametrize("stored", [MCP_RESOURCE, FOREIGN_RESOURCE], ids=["mcp", "other"])
    def test_a_stored_audience_is_not_changed(
        self, api: TestClient, db_factory: sessionmaker, stored: str
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        _bind(db_factory, tokens["access_token"], stored)
        refreshed = self._refreshed(api, tokens)
        assert _stored_token(db_factory, refreshed["access_token"]).resource == stored

    def test_the_mcp_resource_sent_explicitly_wins(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        refreshed = self._refreshed(api, tokens, resource=MCP_RESOURCE)
        assert _stored_token(db_factory, refreshed["access_token"]).resource == MCP_RESOURCE

    def test_emptying_the_list_keeps_a_bound_token_bound(
        self, api: TestClient, db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bound = self._refreshed(api, _public_tokens(api, resource=None))
        self._list(monkeypatch)
        refreshed = self._refreshed(api, bound)
        assert _stored_token(db_factory, refreshed["access_token"]).resource == SURFACE_RESOURCE

    def test_the_scope_rules_do_not_change(self, api: TestClient, db_factory: sessionmaker) -> None:
        tokens = _public_tokens(api, resource=None)
        before = _token_rows(db_factory)

        wider = _refresh(api, tokens["refresh_token"], scope="memory:read memory:admin")
        assert wider.status_code == 400
        assert wider.json()["error"] == "invalid_scope"
        assert _token_rows(db_factory) == before

        narrower = self._refreshed(api, tokens, scope="memory:read")
        stored = _stored_token(db_factory, narrower["access_token"])
        assert (stored.scope, stored.resource) == ("memory:read", SURFACE_RESOURCE)

    def test_the_response_has_the_same_keys(
        self, api: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        listed = self._refreshed(api, _public_tokens(api, resource=None))
        self._list(monkeypatch)
        unlisted = self._refreshed(api, _public_tokens(api, resource=None))
        assert set(listed) == set(unlisted)
        assert SURFACE_RESOURCE_PATH not in repr(listed)

    def test_the_refresh_token_of_another_client_is_refused(
        self, api: TestClient, db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._list(monkeypatch, LEGACY_DCR_CLIENT)
        tokens = _public_tokens(api, resource=None)
        before = _token_rows(db_factory)

        refused = _refresh(api, tokens["refresh_token"], client_id=LEGACY_DCR_CLIENT)

        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_grant"
        assert _token_rows(db_factory) == before
        assert _stored_token(db_factory, tokens["access_token"]).is_refresh_token_active()

    def test_no_surface_audience_to_assign(
        self, api: TestClient, db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Startup refuses this combination; the grant does not rely on it.
        tokens = _public_tokens(api, resource=None)
        monkeypatch.setenv("MCP_BASE_PATH", "/")
        refreshed = self._refreshed(api, tokens)
        assert _stored_token(db_factory, refreshed["access_token"]).resource is None


class TestSurfaceBoundToken:
    """A token bound to the surface value, of a client that is not listed (the row is edited)."""

    def test_refresh_without_resource_keeps_the_surface_value(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        _bind(db_factory, tokens["access_token"], SURFACE_RESOURCE)

        refreshed = _refresh(api, tokens["refresh_token"])

        assert refreshed.status_code == 200, refreshed.text
        stored = _stored_token(db_factory, refreshed.json()["access_token"])
        assert stored.resource == SURFACE_RESOURCE
        # And again, from the refreshed token.
        again = _refresh(api, refreshed.json()["refresh_token"])
        assert again.status_code == 200, again.text
        assert _stored_token(db_factory, again.json()["access_token"]).resource == (
            SURFACE_RESOURCE
        )

    @pytest.mark.parametrize(
        "resource",
        [MCP_RESOURCE, f"{MCP_RESOURCE}/w/{WORKSPACE_ID}", SURFACE_RESOURCE, FOREIGN_RESOURCE],
        ids=["mcp", "mcp-workspace", "surface", "foreign"],
    )
    def test_refresh_naming_a_resource_is_invalid_target_and_consumes_nothing(
        self, api: TestClient, db_factory: sessionmaker, resource: str
    ) -> None:
        tokens = _public_tokens(api, resource=None)
        _bind(db_factory, tokens["access_token"], SURFACE_RESOURCE)
        before = _token_rows(db_factory)

        refused = _refresh(api, tokens["refresh_token"], resource=resource)

        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_target"
        assert _token_rows(db_factory) == before
        refreshed = _refresh(api, tokens["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        assert _stored_token(db_factory, refreshed.json()["access_token"]).resource == (
            SURFACE_RESOURCE
        )

    def test_code_bound_to_the_surface_value(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        """No code is stored with it; a row that held it would keep it."""
        verifier, challenge = _pkce()
        with db_factory() as db:
            db.add(
                OAuth2AuthorizationCode(
                    code="surface-bound-code",
                    client_id=PUBLIC_CLIENT,
                    user_id=USER_ID,
                    redirect_uri=REDIRECT_URI,
                    scope="memory:read",
                    code_challenge=challenge,
                    code_challenge_method="S256",
                    resource=SURFACE_RESOURCE,
                    auth_time=utcnow(),
                    expires_at=utcnow() + timedelta(seconds=600),
                )
            )
            db.commit()

        refused = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": "surface-bound-code",
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE,
            },
        )
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_target"
        assert _token_rows(db_factory) == []

        tokens = _exchange(api, "surface-bound-code", verifier)
        assert _stored_token(db_factory, tokens["access_token"]).resource == SURFACE_RESOURCE


class TestResourceForms:
    """Every form of the MCP resource is accepted and stored as published."""

    @pytest.mark.parametrize(
        "resource",
        [
            f"{MCP_RESOURCE}/w/{WORKSPACE_ID}",
            f"{MCP_RESOURCE}?profile=core",
            f"{MCP_RESOURCE}/w/{WORKSPACE_ID}?profile=core",
            "HTTPS://Memory.Example.Test:443/mcp",
        ],
    )
    def test_authorization_resource_forms(
        self, api: TestClient, db_factory: sessionmaker, resource: str
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge, resource=resource))
        with db_factory() as db:
            stored = db.query(OAuth2AuthorizationCode).filter_by(code=redirect["code"]).one()
            assert stored.resource == MCP_RESOURCE

        tokens = _exchange(api, redirect["code"], verifier, resource=resource)
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE

    @pytest.mark.parametrize("resource", [f"{MCP_RESOURCE}/sse", f"{MCP_RESOURCE}/w/x"])
    def test_token_request_resource_forms(
        self, api: TestClient, db_factory: sessionmaker, resource: str
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge, resource=MCP_RESOURCE))
        tokens = _exchange(api, redirect["code"], verifier, resource=resource)
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE

    @pytest.mark.parametrize(
        "stored",
        [f"{MCP_RESOURCE}/w/{WORKSPACE_ID}", f"{MCP_RESOURCE}?profile=core", f"{MCP_RESOURCE}/"],
    )
    @pytest.mark.parametrize("requested", [None, MCP_RESOURCE, f"{MCP_RESOURCE}/w/{WORKSPACE_ID}"])
    def test_refresh_of_a_token_stored_with_another_form(
        self,
        api: TestClient,
        db_factory: sessionmaker,
        stored: str,
        requested: str | None,
    ) -> None:
        # A token whose audience was stored in another accepted form.
        tokens = _public_tokens(api, resource=None)
        with db_factory() as db:
            row = (
                db.query(OAuth2Token)
                .filter(OAuth2Token.access_token.in_(token_lookup_values(tokens["access_token"])))
                .one()
            )
            row.resource = stored
            db.commit()

        extra = {"resource": requested} if requested else {}
        refreshed = _refresh(api, tokens["refresh_token"], **extra)

        assert refreshed.status_code == 200, refreshed.text
        stored_token = _stored_token(db_factory, refreshed.json()["access_token"])
        assert stored_token.resource == MCP_RESOURCE

    def test_code_stored_with_another_form(self, api: TestClient, db_factory: sessionmaker) -> None:
        verifier, challenge = _pkce()
        with db_factory() as db:
            db.add(
                OAuth2AuthorizationCode(
                    code="workspace-form-code",
                    client_id=PUBLIC_CLIENT,
                    user_id=USER_ID,
                    redirect_uri=REDIRECT_URI,
                    scope="memory:read",
                    code_challenge=challenge,
                    code_challenge_method="S256",
                    resource=f"{MCP_RESOURCE}/w/{WORKSPACE_ID}",
                    auth_time=utcnow(),
                    expires_at=utcnow() + timedelta(seconds=600),
                )
            )
            db.commit()

        tokens = _exchange(api, "workspace-form-code", verifier, resource=MCP_RESOURCE)
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE

    @pytest.mark.parametrize(
        "resource",
        [
            "https://memory.example.test/api/v1",
            "https://memory.example.test",
            "http://memory.example.test/mcp",
            "https://memory.example.test:8443/mcp",
            f"{MCP_RESOURCE}/../api",
        ],
    )
    def test_other_paths_and_origins_are_refused(self, api: TestClient, resource: str) -> None:
        _, challenge = _pkce()
        response = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge, resource=resource),
            follow_redirects=False,
        )
        _assert_error_page(response, "invalid_target")


class TestSingleUse:
    def test_second_exchange_of_a_code_is_invalid_grant(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge))
        first = _exchange(api, redirect["code"], verifier)

        second = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": redirect["code"],
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
            },
        )

        assert second.status_code == 400
        assert second.json()["error"] == "invalid_grant"
        with db_factory() as db:
            assert db.query(OAuth2Token).count() == 1
            assert db.query(OAuth2Token).one().access_token == hash_oauth_token(
                first["access_token"]
            )
        assert _codes(db_factory) == 0


class TestDcrClientsWithoutMemoryScope:
    """A DCR client that registered only non-memory scopes is served."""

    def test_dcr_row_registered_with_claudeai_authorizes(self, api: TestClient) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(
            api, _authorize_params(LEGACY_DCR_CLIENT, challenge=challenge, scope="claudeai")
        )
        tokens = _exchange(api, redirect["code"], verifier, client_id=LEGACY_DCR_CLIENT)
        assert tokens["scope"] == DCR_DEFAULT_SCOPE

    @pytest.mark.parametrize("scope", ["claudeai", "openid offline_access", "openid profile"])
    def test_registration_then_authorization(
        self, api: TestClient, db_factory: sessionmaker, scope: str
    ) -> None:
        with patch("api.routes.oauth.increment_counter", AsyncMock(return_value=1)):
            registered = api.post(
                "/api/v1/oauth/register",
                json={
                    "client_name": "Claude Code",
                    "redirect_uris": [REDIRECT_URI],
                    "scope": scope,
                },
            )
        assert registered.status_code == 201, registered.text
        client_id = registered.json()["client_id"]
        assert registered.json()["scope"] == DCR_DEFAULT_SCOPE
        with db_factory() as db:
            assert db.query(OAuth2Client).filter_by(client_id=client_id).one().scope == (
                DCR_DEFAULT_SCOPE
            )

        verifier, challenge = _pkce()
        redirect = _consent(
            api,
            _authorize_params(client_id, challenge=challenge, scope=scope, resource=MCP_RESOURCE),
        )
        tokens = _exchange(api, redirect["code"], verifier, client_id=client_id)
        assert tokens["scope"] == DCR_DEFAULT_SCOPE
        assert _stored_token(db_factory, tokens["access_token"]).resource == MCP_RESOURCE


class TestRefreshSingleUse:
    def test_second_refresh_with_one_refresh_token_is_invalid_grant(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _public_tokens(api, resource=MCP_RESOURCE)
        first = _refresh(api, tokens["refresh_token"])
        assert first.status_code == 200, first.text

        second = _refresh(api, tokens["refresh_token"])

        assert second.status_code == 400
        assert second.json()["error"] == "invalid_grant"
        with db_factory() as db:
            # The original pair and the one refresh.
            assert db.query(OAuth2Token).count() == 2
            original = (
                db.query(OAuth2Token)
                .filter(OAuth2Token.access_token.in_(token_lookup_values(tokens["access_token"])))
                .one()
            )
            assert original.refresh_token_revoked_at is not None
            assert original.access_token_revoked_at is not None


def _form(api: TestClient, pairs: list[tuple[str, str]]) -> Any:
    """POST a token request whose form may repeat a parameter."""
    return api.post(
        "/api/v1/oauth/token",
        content=urlencode(pairs),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )


_RESOURCE_ORDERS = pytest.mark.parametrize(
    "resources",
    [[FOREIGN_RESOURCE, MCP_RESOURCE], [MCP_RESOURCE, FOREIGN_RESOURCE]],
    ids=["foreign-then-valid", "valid-then-foreign"],
)


class TestRepeatedParameters:
    """Every value of a repeated ``resource`` is checked; other parameters the
    token endpoint reads may be sent once (RFC 6749 §3.1)."""

    @_RESOURCE_ORDERS
    def test_authorization_request_with_two_resources(
        self, api: TestClient, resources: list[str]
    ) -> None:
        _, challenge = _pkce()
        pairs = [*_authorize_params(challenge=challenge).items()]
        pairs += [("resource", resource) for resource in resources]
        response = api.get(f"/api/v1/oauth/authorize?{urlencode(pairs)}", follow_redirects=False)
        _assert_error_page(response, "invalid_target")

    @_RESOURCE_ORDERS
    def test_consent_submission_with_two_resources(
        self, api: TestClient, db_factory: sessionmaker, resources: list[str]
    ) -> None:
        _, challenge = _pkce()
        pairs = [*_authorize_params(challenge=challenge).items()]
        pairs += [("resource", resource) for resource in resources]
        response = api.post(
            f"/api/v1/oauth/authorize?{urlencode(pairs)}",
            data=_consent_form(),
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert _redirect_params(response)["error"] == "invalid_target"
        assert _codes(db_factory) == 0

    @_RESOURCE_ORDERS
    def test_code_exchange_with_two_resources(self, api: TestClient, resources: list[str]) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge, resource=MCP_RESOURCE))
        pairs = [
            ("grant_type", "authorization_code"),
            ("code", redirect["code"]),
            ("redirect_uri", REDIRECT_URI),
            ("client_id", PUBLIC_CLIENT),
            ("code_verifier", verifier),
        ]
        response = _form(api, pairs + [("resource", resource) for resource in resources])

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_target"
        # The refused request did not consume the code.
        assert _exchange(api, redirect["code"], verifier)["access_token"]

    @_RESOURCE_ORDERS
    def test_refresh_with_two_resources(self, api: TestClient, resources: list[str]) -> None:
        tokens = _public_tokens(api, resource=MCP_RESOURCE)
        pairs = [
            ("grant_type", "refresh_token"),
            ("refresh_token", tokens["refresh_token"]),
            ("client_id", PUBLIC_CLIENT),
        ]
        response = _form(api, pairs + [("resource", resource) for resource in resources])

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_target"
        # The refresh token is still usable.
        assert _refresh(api, tokens["refresh_token"]).status_code == 200

    def test_two_valid_resources_are_accepted(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge))
        response = _form(
            api,
            [
                ("grant_type", "authorization_code"),
                ("code", redirect["code"]),
                ("redirect_uri", REDIRECT_URI),
                ("client_id", PUBLIC_CLIENT),
                ("code_verifier", verifier),
                ("resource", MCP_RESOURCE),
                ("resource", f"{MCP_RESOURCE}/w/{WORKSPACE_ID}"),
            ],
        )
        assert response.status_code == 200, response.text
        stored = _stored_token(db_factory, response.json()["access_token"])
        assert stored.resource == MCP_RESOURCE

    @pytest.mark.parametrize("repeated", ["code", "code_verifier", "grant_type", "client_id"])
    def test_repeated_single_valued_parameter_is_invalid_request(
        self, api: TestClient, repeated: str
    ) -> None:
        verifier, challenge = _pkce()
        redirect = _consent(api, _authorize_params(challenge=challenge))
        pairs = [
            ("grant_type", "authorization_code"),
            ("code", redirect["code"]),
            ("redirect_uri", REDIRECT_URI),
            ("client_id", PUBLIC_CLIENT),
            ("code_verifier", verifier),
        ]
        pairs.append(next(pair for pair in pairs if pair[0] == repeated))
        response = _form(api, pairs)

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_request"
        assert repeated in response.json()["error_description"]
        # The refused request did not consume the code.
        assert _exchange(api, redirect["code"], verifier)["access_token"]

    def test_repeated_refresh_token_is_invalid_request(self, api: TestClient) -> None:
        tokens = _public_tokens(api, resource=None)
        response = _form(
            api,
            [
                ("grant_type", "refresh_token"),
                ("refresh_token", tokens["refresh_token"]),
                ("refresh_token", tokens["refresh_token"]),
                ("client_id", PUBLIC_CLIENT),
            ],
        )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_request"


class TestVerifierWithoutChallenge:
    def test_code_issued_without_challenge_is_not_exchanged_with_a_verifier(
        self, api: TestClient
    ) -> None:
        # RFC 9700 §4.8.
        redirect = _consent(api, _authorize_params(CONFIDENTIAL_CLIENT, method=None))
        response = _token(
            api,
            {
                "grant_type": "authorization_code",
                "code": redirect["code"],
                "redirect_uri": REDIRECT_URI,
                "client_id": CONFIDENTIAL_CLIENT,
                "client_secret": CONFIDENTIAL_SECRET,
                "code_verifier": secrets.token_urlsafe(48),
            },
        )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_request"


class TestNonStringFormParts:
    """A multipart *file* part never replaces a form value Authlib reads (#2190).

    The OAuth parameters ride the consent POST's query string; a file part
    with the same name is dropped, so the approve completes with the query's
    values and the code exchanges as usual.
    """

    @pytest.mark.parametrize("name", ["scope", "state"])
    def test_consent_with_a_file_part_issues_a_code_for_the_query_values(
        self, api: TestClient, name: str
    ) -> None:
        verifier, challenge = _pkce()
        params = _authorize_params(challenge=challenge, state="query-state")
        approved = api.post(
            f"/api/v1/oauth/authorize?{urlencode(params)}",
            data=_consent_form(),
            files={name: ("part.txt", b"memory:admin", "text/plain")},
            follow_redirects=False,
        )

        redirect = _redirect_params(approved)
        assert "error" not in redirect, redirect
        assert redirect["state"] == "query-state"
        tokens = _exchange(api, redirect["code"], verifier)
        assert tokens["scope"] == "memory:read memory:write"

    def test_token_request_with_a_file_part_code_is_invalid_request(self, api: TestClient) -> None:
        verifier, challenge = _pkce()
        _consent(api, _authorize_params(challenge=challenge))
        response = api.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
                "client_id": PUBLIC_CLIENT,
                "code_verifier": verifier,
            },
            files={"code": ("code.txt", b"not-a-string", "text/plain")},
        )

        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_request"


class TestOversizedForm:
    """A token request body over 16 KiB is refused before it is parsed (#2200)."""

    @pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
    def test_token_request_over_the_limit_is_invalid_request_413(
        self, api: TestClient, chunked: bool
    ) -> None:
        body = (
            urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": "unused",
                    "redirect_uri": REDIRECT_URI,
                    "client_id": PUBLIC_CLIENT,
                }
            ).encode()
            + b"&pad="
            + b"x" * 16384
        )
        # An iterator makes httpx send the body chunked, without Content-Length.
        content = iter([body[:4096], body[4096:]]) if chunked else body
        response = api.post(
            "/api/v1/oauth/token",
            content=content,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )

        assert response.status_code == 413, response.text
        assert set(response.json()) == {"error", "error_description"}
        assert response.json()["error"] == "invalid_request"
        assert response.headers["cache-control"] == "no-store"


class TestConsentFormAndCsrf:
    """The consent POST reads OAuth parameters from the query only and needs
    the session's CSRF token on both buttons (#2199)."""

    @pytest.mark.parametrize(
        "extra",
        [
            {},
            {"redirect_uri": "https://evil.example/callback"},
            {"code_challenge": "form-challenge-" + "x" * 40, "code_challenge_method": "plain"},
            {"response_type": "token", "resource": "https://other.example/mcp"},
        ],
        ids=["client-and-scope", "redirect-uri", "pkce", "response-type-and-resource"],
    )
    def test_oauth_params_in_the_form_are_ignored(
        self, api: TestClient, db_factory: sessionmaker, extra: dict[str, str]
    ) -> None:
        # THE regression: the query names the public client; a form naming the
        # confidential client with memory:admin must not change the grant.
        verifier, challenge = _pkce()
        params = _authorize_params(challenge=challenge, state="query-state")
        body = {
            "client_id": CONFIDENTIAL_CLIENT,
            "scope": "memory:admin",
            "state": "form-state",
            **extra,
        }
        # A debug line, below the configured level: read it off the logger.
        with patch("api.routes.oauth.logger") as route_logger:
            approved = api.post(
                f"/api/v1/oauth/authorize?{urlencode(params)}",
                data=_consent_form(**body),
                follow_redirects=False,
            )

        redirect = _redirect_params(approved)
        assert "error" not in redirect, redirect
        assert redirect["state"] == "query-state"
        with db_factory() as db:
            stored = db.query(OAuth2AuthorizationCode).one()
            assert stored.client_id == PUBLIC_CLIENT
            assert stored.scope == "memory:read memory:write"
            assert stored.redirect_uri == REDIRECT_URI
        tokens = _exchange(api, redirect["code"], verifier)
        assert tokens["scope"] == "memory:read memory:write"
        # The ignored fields are logged by name, never by value.
        ignored = [
            c
            for c in route_logger.debug.call_args_list
            if c.args == ("oauth_consent_form_params_ignored",)
        ]
        assert len(ignored) == 1, route_logger.debug.call_args_list
        assert ignored[0].kwargs == {"names": sorted(body), "count": len(body)}

    def test_page_tokens_are_the_session_token(self, api: TestClient) -> None:
        _, challenge = _pkce()
        page = api.get(
            "/api/v1/oauth/authorize",
            params=_authorize_params(challenge=challenge),
            follow_redirects=False,
        )
        assert page.status_code == 200, page.text[:300]
        assert _page_csrf_tokens(page) == [consent_csrf_token(SESSION_ID)] * 2

    @pytest.mark.parametrize("confirm", ["yes", "no"])
    @pytest.mark.parametrize(
        "token",
        [None, "", "wrong", "other-session"],
        ids=["missing", "empty", "wrong", "other-session"],
    )
    def test_bad_token_is_an_error_page_and_stores_nothing(
        self, api: TestClient, db_factory: sessionmaker, confirm: str, token: str | None
    ) -> None:
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge)
        form = {"confirm": confirm}
        if token == "other-session":
            form["csrf_token"] = consent_csrf_token("other-sid")
        elif token is not None:
            form["csrf_token"] = token
        with (
            capture_logs() as events,
            patch("api.routes.oauth._save_consent_default_context") as save_default,
        ):
            response = api.post(
                f"/api/v1/oauth/authorize?{urlencode(params)}",
                data={**form, "default_context": "3f2b8c1e-5d6a-4b7c-9e0f-000000000001"},
                follow_redirects=False,
            )

        _assert_error_page(response, "invalid_request")
        assert _CONSENT_CSRF_DESCRIPTION in response.text
        assert "access_denied" not in response.text
        assert _codes(db_factory) == 0
        save_default.assert_not_called()
        rejected = [e for e in events if e["event"] == "oauth_authorize_post_rejected_csrf"]
        assert len(rejected) == 1, events
        assert rejected[0]["client_id"] == PUBLIC_CLIENT
        assert rejected[0]["reason"] == ("missing" if not token else "mismatch")
        if form.get("csrf_token"):
            assert form["csrf_token"] not in repr(events)

    def test_session_without_an_id_is_refused(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge)
        user = _OAuthUser(user_id=USER_ID, email="flow-user@example.test", session_id=None)
        with patch("api.routes.oauth.get_current_user_from_session", return_value=user):
            response = api.post(
                f"/api/v1/oauth/authorize?{urlencode(params)}",
                data=_consent_form(),
                follow_redirects=False,
            )

        _assert_error_page(response, "invalid_request")
        assert _codes(db_factory) == 0

    def test_deny_with_the_token_redirects_with_access_denied(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge, state="deny-state")
        response = api.post(
            f"/api/v1/oauth/authorize?{urlencode(params)}",
            data=_consent_form("no"),
            follow_redirects=False,
        )

        assert response.status_code == 303, response.text[:300]
        redirect = _redirect_params(response)
        assert redirect == {"error": "access_denied", "state": "deny-state"}
        assert _codes(db_factory) == 0

    def test_unregistered_redirect_uri_page_comes_before_the_token_check(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # The #218 pre-check keeps its place: the redirect_uri page, not the
        # CSRF page, even without a token.
        _, challenge = _pkce()
        params = {
            **_authorize_params(challenge=challenge),
            "redirect_uri": "https://evil.example/callback",
        }
        response = api.post(
            f"/api/v1/oauth/authorize?{urlencode(params)}",
            data={"confirm": "yes"},
            follow_redirects=False,
        )

        assert response.status_code == 400
        assert "location" not in response.headers
        assert "https://evil.example/callback" in response.text
        assert _CONSENT_CSRF_DESCRIPTION not in response.text
        assert _codes(db_factory) == 0


_EVIL_REDIRECT_URI = "https://evil.example/callback"


def _repeated_pairs(name: str, second: str | None = None) -> list[tuple[str, str]]:
    """A valid authorization request whose ``name`` is sent twice.

    The second value is ``second``, or the first one again.
    """
    _, challenge = _pkce()
    params = _authorize_params(challenge=challenge)
    pairs = list(params.items())
    return [*pairs, (name, params[name] if second is None else second)]


_SINGLE_VALUED = pytest.mark.parametrize(
    ("name", "other"),
    [
        ("response_type", "token"),
        ("client_id", CONFIDENTIAL_CLIENT),
        ("redirect_uri", _EVIL_REDIRECT_URI),
        ("scope", "memory:read memory:admin"),
        ("state", "second-state"),
        ("code_challenge", "second-challenge-" + "y" * 40),
        ("code_challenge_method", "plain"),
    ],
)


def _assert_repeat_page(response: Any, name: str) -> None:
    _assert_error_page(response, "invalid_request")
    assert f"Parameter {name} is included more than once" in response.text
    # The consent page was not rendered.
    assert _page_csrf_tokens(response) == []


class TestRepeatedAuthorizationParameters:
    """A parameter /authorize reads as one value may be sent once (RFC 6749
    §3.1): a repeat gets the error page on the GET and on the consent POST,
    never a redirect. ``resource`` may repeat (RFC 8707 §2) (#2208)."""

    @_SINGLE_VALUED
    @pytest.mark.parametrize("same", [True, False], ids=["same-value", "two-values"])
    def test_authorization_request_with_a_repeat_is_an_error_page(
        self, api: TestClient, name: str, other: str, same: bool
    ) -> None:
        pairs = _repeated_pairs(name, None if same else other)
        with capture_logs() as events:
            response = api.get(
                f"/api/v1/oauth/authorize?{urlencode(pairs)}", follow_redirects=False
            )

        _assert_repeat_page(response, name)
        rejected = [
            e
            for e in events
            if e["event"] == "oauth_authorize_get_rejected"
            and e.get("reason") == "repeated_parameter"
        ]
        assert len(rejected) == 1, events
        assert rejected[0]["param"] == name
        assert "second-state" not in repr(rejected)
        assert _EVIL_REDIRECT_URI not in repr(rejected)

    @pytest.mark.parametrize(
        "uris",
        [[REDIRECT_URI, _EVIL_REDIRECT_URI], [_EVIL_REDIRECT_URI, REDIRECT_URI]],
        ids=["registered-then-evil", "evil-then-registered"],
    )
    def test_two_redirect_uris_in_either_order(self, api: TestClient, uris: list[str]) -> None:
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge)
        del params["redirect_uri"]
        pairs = [*params.items(), *(("redirect_uri", uri) for uri in uris)]
        response = api.get(f"/api/v1/oauth/authorize?{urlencode(pairs)}", follow_redirects=False)

        _assert_repeat_page(response, "redirect_uri")

    def test_two_client_ids_are_a_repeat_not_an_unknown_client(self, api: TestClient) -> None:
        pairs = _repeated_pairs("client_id", "no-such-client")
        response = api.get(f"/api/v1/oauth/authorize?{urlencode(pairs)}", follow_redirects=False)

        _assert_repeat_page(response, "client_id")

    def test_two_mcp_resources_still_get_the_consent_page(self, api: TestClient) -> None:
        _, challenge = _pkce()
        pairs = [
            *_authorize_params(challenge=challenge).items(),
            ("resource", MCP_RESOURCE),
            ("resource", MCP_RESOURCE),
        ]
        response = api.get(f"/api/v1/oauth/authorize?{urlencode(pairs)}", follow_redirects=False)

        assert response.status_code == 200, response.text[:300]
        assert _page_csrf_tokens(response) == [consent_csrf_token(SESSION_ID)] * 2

    def test_signed_out_request_with_a_repeat_goes_to_sign_in(self, api: TestClient) -> None:
        pairs = _repeated_pairs("state", "second-state")
        with patch("api.routes.oauth.get_current_user_from_session", return_value=None):
            response = api.get(
                f"/api/v1/oauth/authorize?{urlencode(pairs)}", follow_redirects=False
            )

        assert response.status_code in (302, 307), response.text[:300]
        assert response.headers["location"].startswith(f"{FRONTEND}/login?return_to=")

    @_SINGLE_VALUED
    @pytest.mark.parametrize("same", [True, False], ids=["same-value", "two-values"])
    def test_consent_approval_with_a_repeat_stores_no_code(
        self, api: TestClient, db_factory: sessionmaker, name: str, other: str, same: bool
    ) -> None:
        pairs = _repeated_pairs(name, None if same else other)
        with capture_logs() as events:
            response = api.post(
                f"/api/v1/oauth/authorize?{urlencode(pairs)}",
                data=_consent_form(),
                follow_redirects=False,
            )

        _assert_repeat_page(response, name)
        assert _codes(db_factory) == 0
        rejected = [e for e in events if e["event"] == "oauth_authorize_post_rejected"]
        assert len(rejected) == 1, events
        assert rejected[0]["reason"] == "repeated_parameter"
        assert rejected[0]["param"] == name
        assert "second-state" not in repr(rejected)
        assert _EVIL_REDIRECT_URI not in repr(rejected)

    @pytest.mark.parametrize(
        "uris",
        [[REDIRECT_URI, _EVIL_REDIRECT_URI], [_EVIL_REDIRECT_URI, REDIRECT_URI]],
        ids=["registered-then-evil", "evil-then-registered"],
    )
    def test_consent_denial_with_two_redirect_uris_does_not_redirect(
        self, api: TestClient, db_factory: sessionmaker, uris: list[str]
    ) -> None:
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge)
        del params["redirect_uri"]
        pairs = [*params.items(), *(("redirect_uri", uri) for uri in uris)]
        response = api.post(
            f"/api/v1/oauth/authorize?{urlencode(pairs)}",
            data=_consent_form("no"),
            follow_redirects=False,
        )

        _assert_repeat_page(response, "redirect_uri")
        assert _codes(db_factory) == 0

    def test_repeat_page_comes_before_the_csrf_check(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        pairs = _repeated_pairs("state", "second-state")
        response = api.post(
            f"/api/v1/oauth/authorize?{urlencode(pairs)}",
            data={"confirm": "yes"},
            follow_redirects=False,
        )

        _assert_repeat_page(response, "state")
        assert _CONSENT_CSRF_DESCRIPTION not in response.text
        assert _codes(db_factory) == 0

    def test_repeated_oauth_names_in_the_consent_form_are_ignored(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # #2199: the form carries no OAuth parameter, so a repeat there is
        # not a repeat of the query's single value.
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge, state="query-state")
        form = [
            *_consent_form().items(),
            ("state", "form-state-1"),
            ("state", "form-state-2"),
            ("client_id", CONFIDENTIAL_CLIENT),
            ("client_id", PUBLIC_CLIENT),
        ]
        approved = api.post(
            f"/api/v1/oauth/authorize?{urlencode(params)}",
            content=urlencode(form),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )

        redirect = _redirect_params(approved)
        assert "error" not in redirect, redirect
        assert redirect["state"] == "query-state"
        assert _codes(db_factory) == 1


class TestEmptyRepeatedParameters:
    @pytest.mark.parametrize("method", ["get", "post"])
    @pytest.mark.parametrize(
        "name", ["client_id", "redirect_uri", "scope", "state", "code_challenge", "response_type"]
    )
    @pytest.mark.parametrize("empty_first", [False, True])
    def test_authorize_counts_empty_occurrences(self, api, db_factory, method, name, empty_first):
        _, challenge = _pkce()
        params = _authorize_params(challenge=challenge)
        value = params.pop(name)
        values = ["", value] if empty_first else [value, ""]
        pairs = [*params.items(), *((name, v) for v in values)]
        url = f"/api/v1/oauth/authorize?{urlencode(pairs)}"
        response = (
            api.get(url, follow_redirects=False)
            if method == "get"
            else api.post(url, data=_consent_form(), follow_redirects=False)
        )
        _assert_repeat_page(response, name)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert _codes(db_factory) == 0

    @pytest.mark.parametrize(
        "name", ["grant_type", "client_id", "code", "code_verifier", "refresh_token"]
    )
    @pytest.mark.parametrize("empty_first", [False, True])
    def test_token_counts_empty_occurrences(self, api, name, empty_first):
        fields = {
            "grant_type": "authorization_code",
            "client_id": PUBLIC_CLIENT,
            "code": "unconsumed-code",
            "code_verifier": "secret-verifier",
            "refresh_token": "secret-refresh",
        }
        value = fields.pop(name)
        values = ["", value] if empty_first else [value, ""]
        response = api.post(
            "/api/v1/oauth/token",
            content=urlencode([*fields.items(), *((name, v) for v in values)]),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert response.status_code == 400
        assert response.json() == {
            "error": "invalid_request",
            "error_description": f"Parameter {name} is included more than once",
        }
