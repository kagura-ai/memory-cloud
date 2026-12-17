"""Cursor's native ``cursor://`` callback through authorize and token (#3207).

DCR accepts ``cursor://anysphere.cursor-mcp/oauth/callback`` as one exact
string. These tests pin that nothing else changes for it at ``/authorize``
and ``/token``: the stored string is matched as written (any variant gets
the error page and never a redirect), PKCE S256 stays mandatory, an approved
consent answers a plain 303 to the app (no loopback interstitial), and the
code is exchanged only with the same ``redirect_uri`` and the verifier.

Drives the real Authlib server against an in-memory SQLite database (the
pattern of ``test_oauth_authorization_code_flow.py``).
"""

from __future__ import annotations

import re
import secrets
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch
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

from api.main import app  # noqa: E402
from auth.consent_csrf import consent_csrf_token  # noqa: E402
from auth.mcp_scopes import DCR_DEFAULT_SCOPE  # noqa: E402
from auth.oauth2_server import _OAuthUser  # noqa: E402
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

FRONTEND = "https://memory.example.test"
NATIVE_URI = "cursor://anysphere.cursor-mcp/oauth/callback"
CLIENT_ID = "oauth_cursor_native"
USER_ID = "cursor-user"
SESSION_ID = "sid-cursor"
VARIANTS = [
    "cursor://anysphere.cursor-mcp/oauth/callback/",
    "CURSOR://anysphere.cursor-mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback?x=1",
    "cursor://anysphere.cursor-mcp/oauth/other",
    "cursor://evil.example/oauth/callback",
    "vscode://anysphere.cursor-mcp/oauth/callback",
]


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
        AuditLog,
    ):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(OAuthTokenStorage(id=1, mode="hashed"))
        db.add(
            User(
                user_id=USER_ID,
                email="cursor-user@example.test",
                name="Cursor User",
                role="user",
                is_initial_admin=False,
                auth_method="oauth",
                auth_provider="google",
            )
        )
        # What DCR stores for a registration holding only the native callback.
        db.add(
            OAuth2Client(
                client_id=CLIENT_ID,
                client_secret_hash="",
                client_name="Cursor",
                redirect_uris=[NATIVE_URI],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope=DCR_DEFAULT_SCOPE,
                token_endpoint_auth_method="none",
                provider="cursor",
            )
        )
        db.commit()
    yield factory
    engine.dispose()


@pytest.fixture
def api(db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    monkeypatch.setattr(get_settings(), "oauth_pkce_required", True)
    user = _OAuthUser(user_id=USER_ID, email="cursor-user@example.test", session_id=SESSION_ID)
    with (
        patch("api.routes.oauth.get_sync_session", side_effect=db_factory),
        patch("api.routes.oauth.get_current_user_from_session", return_value=user),
        patch("auth.oauth2_server.browser_session_is_live", return_value=True),
    ):
        yield TestClient(app, base_url="https://testserver")


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, create_s256_code_challenge(verifier)


def _params(
    redirect_uri: str = NATIVE_URI,
    *,
    challenge: str | None = None,
    method: str | None = "S256",
) -> dict[str, str]:
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": redirect_uri,
        "state": "cursor-state",
        "scope": "memory:read memory:write",
        "locale": "en",
    }
    if challenge is not None:
        params["code_challenge"] = challenge
    if method is not None:
        params["code_challenge_method"] = method
    return params


def _approve(api: TestClient, params: dict[str, str]) -> Any:
    return api.post(
        f"/api/v1/oauth/authorize?{urlencode(params)}",
        data={"confirm": "yes", "csrf_token": consent_csrf_token(SESSION_ID)},
        follow_redirects=False,
    )


def _assert_error_page(response: Any) -> None:
    assert response.status_code == 400, response.text[:300]
    assert "location" not in response.headers
    assert response.headers["content-type"].startswith("text/html")
    assert 'name="confirm" value="yes"' not in response.text


def _code(api: TestClient, challenge: str) -> str:
    approved = _approve(api, _params(challenge=challenge))
    assert approved.status_code == 303, approved.text[:300]
    location = approved.headers["location"]
    assert location.startswith(NATIVE_URI + "?"), location
    return parse_qs(urlsplit(location).query)["code"][0]


def _exchange(api: TestClient, code: str, verifier: str, redirect_uri: str = NATIVE_URI) -> Any:
    return api.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        },
    )


class TestAuthorize:
    def test_consent_page_renders_for_the_native_callback(self, api: TestClient) -> None:
        _, challenge = _pkce()

        page = api.get("/api/v1/oauth/authorize", params=_params(challenge=challenge))

        assert page.status_code == 200, page.text[:300]
        assert "Authorize</button>" in page.text
        assert '<strong class="redirect-host">cursor://anysphere.cursor-mcp</strong>' in page.text

    def test_approval_redirects_to_the_app_with_code_and_state(self, api: TestClient) -> None:
        _, challenge = _pkce()

        approved = _approve(api, _params(challenge=challenge))

        assert approved.status_code == 303, approved.text[:300]
        location = approved.headers["location"]
        parts = urlsplit(location)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == NATIVE_URI
        query = parse_qs(parts.query)
        assert set(query) == {"code", "state"}
        assert query["state"] == ["cursor-state"]
        # No loopback interstitial page for an app scheme.
        assert not re.search(r'id="continue"', approved.text)

    @pytest.mark.parametrize("method", [None, "plain"])
    def test_without_an_s256_challenge_no_code_is_issued(
        self, api: TestClient, db_factory: sessionmaker, method: str | None
    ) -> None:
        verifier, _ = _pkce()
        params = _params(challenge=None if method is None else verifier, method=method)

        page = api.get("/api/v1/oauth/authorize", params=params)
        _assert_error_page(page)
        assert "invalid_request" in page.text

        # The consent submission is refused too: an error to the registered
        # callback (RFC 6749 §4.1.2.1), never a code.
        approved = _approve(api, params)
        assert approved.status_code == 303, approved.text[:300]
        location = approved.headers["location"]
        assert location.startswith(NATIVE_URI + "?"), location
        query = parse_qs(urlsplit(location).query)
        assert query["error"] == ["invalid_request"]
        assert "code" not in query
        with db_factory() as db:
            assert db.query(OAuth2AuthorizationCode).count() == 0

    @pytest.mark.parametrize("variant", VARIANTS)
    def test_a_variant_gets_the_error_page_and_no_redirect(
        self, api: TestClient, variant: str
    ) -> None:
        _, challenge = _pkce()

        page = api.get("/api/v1/oauth/authorize", params=_params(variant, challenge=challenge))
        _assert_error_page(page)
        approved = _approve(api, _params(variant, challenge=challenge))
        _assert_error_page(approved)


class TestToken:
    def test_the_code_is_exchanged_with_the_native_callback(self, api: TestClient) -> None:
        verifier, challenge = _pkce()
        code = _code(api, challenge)

        response = _exchange(api, code, verifier)

        assert response.status_code == 200, response.text
        assert response.json()["access_token"]
        assert response.json()["refresh_token"]

    @pytest.mark.parametrize("variant", VARIANTS)
    def test_a_variant_redirect_uri_fails_the_exchange(self, api: TestClient, variant: str) -> None:
        verifier, challenge = _pkce()
        code = _code(api, challenge)

        response = _exchange(api, code, verifier, redirect_uri=variant)

        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_grant"

    def test_a_wrong_verifier_fails_the_exchange(self, api: TestClient) -> None:
        _, challenge = _pkce()
        code = _code(api, challenge)

        response = _exchange(api, code, secrets.token_urlsafe(48))

        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_grant"
