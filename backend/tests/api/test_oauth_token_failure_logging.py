"""Why a ``POST /token`` failed, from the log alone (#3208).

A failed token request logs the server's own OAuth error code and the grant
type on ``token_response_obj``, and a refused refresh token says which
client sent it and whether it was rotated or revoked. No token value,
digest, verifier or client-supplied free text reaches the log: the request
line names only the form fields the endpoint knows and counts the others.

Drives ``POST /token`` through the real Authlib server against an in-memory
SQLite database (the pattern of ``test_oauth_google_connected_apps_refresh.py``).
"""

from __future__ import annotations

import secrets
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from structlog.testing import capture_logs  # noqa: E402

from api.main import app  # noqa: E402
from auth.mcp_scopes import DCR_DEFAULT_SCOPE  # noqa: E402
from auth.oauth_token_storage import hash_oauth_token  # noqa: E402
from models.auth import (  # noqa: E402
    AuditLog,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthTokenStorage,
    User,
)
from models.oidc import OIDCGrant  # noqa: E402
from services.oauth_grant_revocation import revoke_oauth_grants_sync  # noqa: E402
from utils.datetime import utcnow  # noqa: E402

FRONTEND = "https://memory.example.test"
MCP_RESOURCE = f"{FRONTEND}/mcp"
USER_ID = "log-user"
CLIENT = "oauth_log_codex"


@pytest.fixture
def db_factory() -> Iterator[sessionmaker]:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for model in (
        User,
        OAuth2Client,
        OAuth2Token,
        OAuthTokenStorage,
        AuditLog,
        OAuth2AuthorizationCode,
        OAuth2DeviceCode,
        OIDCGrant,
    ):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(OAuthTokenStorage(id=1, mode="hashed"))
        db.add(
            User(
                user_id=USER_ID,
                email="log-user@example.test",
                name="Log User",
                role="user",
                is_initial_admin=False,
                auth_method="oauth",
                auth_provider="google",
            )
        )
        db.add(
            OAuth2Client(
                client_id=CLIENT,
                client_name="Codex",
                redirect_uris=["http://127.0.0.1:1455/auth/callback"],
                provider="codex",
                client_secret_hash="",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope=DCR_DEFAULT_SCOPE,
                token_endpoint_auth_method="none",
            )
        )
        db.commit()
    yield factory
    engine.dispose()


@pytest.fixture
def api(db_factory: sessionmaker, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    with patch("api.routes.oauth.get_sync_session", side_effect=db_factory):
        # Authlib refuses the OAuth endpoints over plain http.
        yield TestClient(app, base_url="https://testserver")


def _issue(db_factory: sessionmaker) -> dict[str, str]:
    tokens = {"access_token": secrets.token_urlsafe(32), "refresh_token": secrets.token_urlsafe(32)}
    with db_factory() as db:
        db.add(
            OAuth2Token(
                client_id=CLIENT,
                user_id=USER_ID,
                token_type="Bearer",
                access_token=hash_oauth_token(tokens["access_token"]),
                refresh_token=hash_oauth_token(tokens["refresh_token"]),
                scope="memory:read memory:write",
                expires_in=3600,
                resource=MCP_RESOURCE,
                revoked=False,
            )
        )
        db.commit()
    return tokens


def _refresh(api: TestClient, refresh_token: str, client_id: str = CLIENT) -> Any:
    return api.post(
        "/api/v1/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )


def _events(logs: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == name]


def _assert_no_token_material(logs: list[dict[str, Any]], *values: str) -> None:
    text = repr(logs)
    for value in values:
        assert value not in text
        assert hash_oauth_token(value) not in text


class TestRefreshFailure:
    def test_a_rotated_refresh_token_names_the_client_and_the_cause(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _issue(db_factory)
        first = _refresh(api, tokens["refresh_token"])
        assert first.status_code == 200, first.text

        with capture_logs() as logs:
            second = _refresh(api, tokens["refresh_token"])

        assert second.status_code == 400
        assert second.json()["error"] == "invalid_grant"
        [response] = _events(logs, "token_response_obj")
        assert response["status"] == 400
        assert response["error"] == "invalid_grant"
        assert response["grant_type"] == "refresh_token"
        [invalid] = _events(logs, "oauth_refresh_token_invalid")
        assert invalid["client_id"] == CLIENT
        assert invalid["rotated"] is True
        assert invalid["revoked"] is False
        assert isinstance(invalid["seconds_since_rotation"], int)
        assert invalid["seconds_since_rotation"] >= 0
        assert "token_id" in invalid
        _assert_no_token_material(
            logs,
            tokens["refresh_token"],
            tokens["access_token"],
            first.json()["refresh_token"],
            first.json()["access_token"],
        )

    def test_a_revoked_grant_is_not_reported_as_rotated(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _issue(db_factory)
        with db_factory() as db:
            revoke_oauth_grants_sync(db, USER_ID)
            db.commit()

        with capture_logs() as logs:
            response = _refresh(api, tokens["refresh_token"])

        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"
        [invalid] = _events(logs, "oauth_refresh_token_invalid")
        assert invalid["client_id"] == CLIENT
        assert invalid["revoked"] is True
        assert invalid["rotated"] is False
        assert "seconds_since_rotation" not in invalid
        _assert_no_token_material(logs, tokens["refresh_token"], tokens["access_token"])

    def test_an_unknown_client_logs_invalid_client(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _issue(db_factory)

        with capture_logs() as logs:
            response = _refresh(api, tokens["refresh_token"], client_id="oauth_unknown")

        assert response.status_code in (400, 401)
        assert response.json()["error"] == "invalid_client"
        [line] = _events(logs, "token_response_obj")
        assert line["status"] == response.status_code
        assert line["error"] == "invalid_client"
        assert line["grant_type"] == "refresh_token"
        _assert_no_token_material(logs, tokens["refresh_token"], tokens["access_token"])

    def test_a_successful_refresh_logs_no_error(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        tokens = _issue(db_factory)

        with capture_logs() as logs:
            response = _refresh(api, tokens["refresh_token"])

        assert response.status_code == 200, response.text
        [line] = _events(logs, "token_response_obj")
        assert line["status"] == 200
        assert "error" not in line
        _assert_no_token_material(
            logs,
            tokens["refresh_token"],
            tokens["access_token"],
            response.json()["refresh_token"],
            response.json()["access_token"],
        )

    def test_a_code_exchange_failure_logs_no_code_or_verifier(self, api: TestClient) -> None:
        code = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)

        with capture_logs() as logs:
            response = api.post(
                "/api/v1/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "client_id": CLIENT,
                    "redirect_uri": "http://127.0.0.1:1455/auth/callback",
                },
            )

        assert response.status_code == 400
        [line] = _events(logs, "token_response_obj")
        assert line["error"] == response.json()["error"]
        assert line["grant_type"] == "authorization_code"
        _assert_no_token_material(logs, code, verifier)

    def test_a_free_text_grant_type_is_not_logged(self, api: TestClient) -> None:
        marker = "free-text-" + secrets.token_hex(8)

        with capture_logs() as logs:
            response = api.post(
                "/api/v1/oauth/token", data={"grant_type": marker, "client_id": CLIENT}
            )

        assert response.status_code >= 400
        assert marker not in repr(logs)
        [line] = _events(logs, "token_response_obj")
        assert line["grant_type"] == "other"
        assert line["error"] == response.json()["error"]


class TestExpiredCode:
    def test_an_expired_code_is_logged_without_any_part_of_it(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        code = secrets.token_urlsafe(32)
        with db_factory() as db:
            db.add(
                OAuth2AuthorizationCode(
                    code=code,
                    client_id=CLIENT,
                    user_id=USER_ID,
                    redirect_uri="http://127.0.0.1:1455/auth/callback",
                    scope="memory:read",
                    code_challenge="c" * 43,
                    code_challenge_method="S256",
                    expires_at=utcnow() - timedelta(minutes=1),
                )
            )
            db.commit()
        with capture_logs() as logs:
            response = api.post(
                "/api/v1/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": CLIENT,
                    "redirect_uri": "http://127.0.0.1:1455/auth/callback",
                    "code_verifier": "v" * 43,
                },
            )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"
        (line,) = _events(logs, "oauth_authorization_code_expired")
        assert line["client_id"] == CLIENT
        assert code[:8] not in repr(logs)


class TestRequestLine:
    def test_known_parameter_names_are_logged(self, api: TestClient) -> None:
        with capture_logs() as logs:
            _refresh(api, secrets.token_urlsafe(32))

        [line] = _events(logs, "token_request")
        assert line["params"] == ["client_id", "grant_type", "refresh_token"]
        assert line["unknown_params"] == 0

    def test_a_token_sent_as_a_bare_body_is_not_logged(self, api: TestClient) -> None:
        # A misconfigured client posting the token itself as the body: the
        # form parser reads it as a field name with an empty value.
        token = secrets.token_urlsafe(32)

        with capture_logs() as logs:
            response = api.post(
                "/api/v1/oauth/token",
                content=token,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

        assert response.status_code >= 400
        assert token not in repr(logs)
        [line] = _events(logs, "token_request")
        assert line["params"] == []
        assert line["unknown_params"] == 1

    def test_an_unknown_client_id_is_not_logged(
        self, api: TestClient, db_factory: sessionmaker
    ) -> None:
        # ``client_id`` is client input until a client row matches it.
        tokens = _issue(db_factory)
        marker = "free-text-" + secrets.token_hex(8)

        with capture_logs() as logs:
            response = _refresh(api, tokens["refresh_token"], client_id=marker)

        assert response.json()["error"] == "invalid_client"
        assert marker not in repr(logs)
