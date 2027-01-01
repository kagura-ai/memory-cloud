"""The OAuth rows of an account and the authorization server over them (#3407).

``OAuthRows`` holds one account, a set of clients per host profile and an
active access row for each additional profile. It writes a code, a device code
or a token of a chosen profile, runs the authorization server of a profile on
a session of its own and reads a row back column by column.

The fixture ``rows`` is one on SQLite.

``ModuleLog`` records what ``auth.oauth2_server`` and ``api.routes.oauth`` log.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from api.routes import oauth as oauth_routes
from auth import oauth2_server
from auth.consent_csrf import (
    ConsentState,
    consent_page_time,
    consent_state_token,
    request_parameters_digest,
)
from auth.mcp_resource import profile_mcp_resource_identifier
from auth.oauth2_server import _OAuthUser, create_authorization_server
from auth.oauth_profile import AUTHORIZATION_CODE, DEVICE_CODE, REFRESH_TOKEN
from auth.oauth_token_storage import hash_oauth_token
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import (
    AuditLog,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthTokenStorage,
    User,
    Workspace,
)
from services.oauth_client_state import client_state_digest
from utils.datetime import utcnow

ORIGIN = "https://memory.example.test"
CALLBACK = "https://client.example.test/callback"
KEPT_CALLBACK = "https://oauth-redirect.googleusercontent.com/r/example-connected-app"
SCOPE = "memory:read memory:write"
VERIFIER = "a-code-verifier-of-the-tests-0123456789-0123456789"
CLIENT_SECRET = "a-client-secret-of-the-tests"
USER_ID = "oauth-rows-user"
SESSION_ID = "sid-oauth-rows"
#: Values that no row carries.
UNKNOWN_VALUE = "value-without-a-row"
UNKNOWN_USER_CODE = "ZZZZZZZZ"

#: The host each profile id is asked on.
HOSTS = {
    "default": "memory.example.test",
    "second": "second.example.org",
    "third": "third.example.net",
}
ROLES = ("web", "kept", "device", "secret")
ROW_MODELS = (OAuth2AuthorizationCode, OAuth2DeviceCode, OAuth2Token)


def client_id_of(role: str, profile: str = "default") -> str:
    return f"{role}-of-{profile}"


def _client(role: str, profile: str) -> OAuth2Client:
    columns: dict[str, Any] = {
        "client_id": client_id_of(role, profile),
        "client_name": "OAuth client",
        "client_secret_hash": "",
        "redirect_uris": [CALLBACK],
        "grant_types": [AUTHORIZATION_CODE, REFRESH_TOKEN],
        "response_types": ["code"],
        "scope": SCOPE,
        "token_endpoint_auth_method": "none",
        "provider": "custom",
    }
    if role == "kept":
        columns |= {"provider": "google_connected_apps", "redirect_uris": [KEPT_CALLBACK]}
    elif role == "device":
        columns |= {"redirect_uris": [], "grant_types": [DEVICE_CODE, REFRESH_TOKEN]}
    elif role == "secret":
        columns |= {
            "client_secret_hash": hashlib.sha256(CLIENT_SECRET.encode()).hexdigest(),
            "token_endpoint_auth_method": "client_secret_post",
        }
    client = OAuth2Client(**columns)
    client.host_profile = None if profile == "default" else profile
    return client


@dataclass(frozen=True)
class Seeded:
    """One stored row and the values a client presents for it."""

    model: Any
    id: Any
    #: The code, the device code or the refresh token.
    value: str
    #: The access token of a token row, the user code of a device code.
    other: str = ""


@dataclass(frozen=True)
class Grant:
    """The token rows of one grant in the order of issue: all but the last are rotated."""

    rotated: tuple[Seeded, ...]
    live: Seeded
    grant_id: uuid.UUID | None

    @property
    def tokens(self) -> tuple[Seeded, ...]:
        return (*self.rotated, self.live)


class ModuleLog:
    """The lines two modules log at ``info`` and above, client ids by their role."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.lines: list[dict[str, Any]] = []
        for module in (oauth2_server, oauth_routes):
            monkeypatch.setattr(module, "logger", self)

    def clear(self) -> None:
        self.lines.clear()

    def events(self) -> list[str]:
        return [line["event"] for line in self.lines]

    def named(self, event: str) -> list[dict[str, Any]]:
        """The lines of ``event`` without the event itself."""
        return [
            {key: value for key, value in line.items() if key != "event"}
            for line in self.lines
            if line["event"] == event
        ]

    def debug(self, event: str, **_fields: Any) -> None:
        return

    def _keep(self, event: str, **fields: Any) -> None:
        for profile in HOSTS:
            for role in ROLES:
                event = event.replace(client_id_of(role, profile), f"<{role}>")
        self.lines.append({"event": event, **fields})

    info = warning = error = exception = _keep


@dataclass
class OAuthRows:
    factory: sessionmaker
    log: ModuleLog
    engine: Any
    #: Called after the server answered and before the request commits.
    before_commit: Callable[[], None] | None = None

    # --- rows -------------------------------------------------------------------------

    def _add(self, row: Any) -> Any:
        with self.factory() as db:
            db.add(row)
            db.commit()
            return row.id

    def code(
        self,
        *,
        client: str = client_id_of("web"),
        profile: str | None = None,
        resource: str | None = None,
        grant_id: uuid.UUID | None = None,
        expires_in: int = 600,
    ) -> Seeded:
        value = secrets.token_urlsafe(36)
        row = OAuth2AuthorizationCode(
            code=value,
            client_id=client,
            user_id=USER_ID,
            redirect_uri=CALLBACK,
            scope=SCOPE,
            code_challenge=create_s256_code_challenge(VERIFIER),
            code_challenge_method="S256",
            resource=resource,
            auth_time=utcnow(),
            expires_at=utcnow() + timedelta(seconds=expires_in),
        )
        row.host_profile = profile
        row.grant_id = grant_id
        return Seeded(OAuth2AuthorizationCode, self._add(row), value)

    def token(
        self,
        *,
        client: str = client_id_of("web"),
        profile: str | None = None,
        resource: str | None = None,
        grant_id: uuid.UUID | None = None,
        revoked_at: datetime | None = None,
    ) -> Seeded:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        row = OAuth2Token(
            client_id=client,
            user_id=USER_ID,
            access_token=hash_oauth_token(access),
            refresh_token=hash_oauth_token(refresh),
            scope=SCOPE,
            issued_at=utcnow(),
            expires_in=3600,
            resource=resource,
            access_token_revoked_at=revoked_at,
            refresh_token_revoked_at=revoked_at,
        )
        row.host_profile = profile
        row.grant_id = grant_id
        return Seeded(OAuth2Token, self._add(row), refresh, access)

    def device(
        self,
        *,
        client: str = client_id_of("device"),
        profile: str | None = None,
        approved: bool = False,
        grant_id: uuid.UUID | None = None,
    ) -> Seeded:
        value, user_code = secrets.token_urlsafe(32), secrets.token_hex(4).upper()
        row = OAuth2DeviceCode(
            device_code=value,
            user_code=user_code,
            client_id=client,
            scope=SCOPE,
            expires_at=utcnow() + timedelta(minutes=10),
            user_id=USER_ID if approved else None,
            authorized_at=utcnow() if approved else None,
        )
        row.host_profile = profile
        row.grant_id = grant_id
        return Seeded(OAuth2DeviceCode, self._add(row), value, user_code)

    def grant(self, profile: str, *, with_id: bool = True) -> Grant:
        """A grant of the client ``web`` of ``profile`` after two refreshes."""
        grant_id = uuid.uuid4() if with_id else None
        columns: dict[str, Any] = {
            "client": client_id_of("web", profile),
            "profile": None if profile == "default" else profile,
            "resource": own_resource(profile),
            "grant_id": grant_id,
        }
        rotated = tuple(
            self.token(**columns, revoked_at=utcnow() - timedelta(minutes=minutes))
            for minutes in (20, 10)
        )
        return Grant(rotated, self.token(**columns), grant_id)

    def grant_state(self, grant: Grant) -> list[dict[str, Any] | None]:
        """Every column of the token rows of ``grant``."""
        return [self.columns(row) for row in grant.tokens]

    def columns(self, seeded: Seeded) -> dict[str, Any] | None:
        """Every column of the row as a session of its own reads it; None when it is gone."""
        with self.factory() as db:
            row = db.get(seeded.model, seeded.id)
            if row is None:
                return None
            return {attr.key: getattr(row, attr.key) for attr in inspect(seeded.model).column_attrs}

    def all(self, model: Any) -> list[Any]:
        with self.factory() as db:
            return list(db.scalars(select(model).order_by(model.id)))

    def counts(self) -> dict[str, int]:
        with self.factory() as db:
            return {
                model.__tablename__: db.scalar(select(func.count()).select_from(model)) or 0
                for model in ROW_MODELS
            }

    # --- the authorization server -----------------------------------------------------

    def _request(self, profile: str, path: str, query: dict[str, str], form: Any) -> Request:
        host = HOSTS[profile]
        request = Request(
            {
                "type": "http",
                "scheme": "https",
                "method": "POST",
                "path": path,
                "server": (host, 443),
                "client": ("192.0.2.10", 50000),
                "query_string": urlencode(query).encode(),
                "headers": [(b"host", host.encode())],
            }
        )
        request.state.form_data = dict(form)
        request.state.form_items = list(form.items())
        return request

    def _run(self, profile: str, call: Any) -> Any:
        """Run ``call`` on a server for ``profile``; what a request commits is committed.

        ``log`` holds the lines of the call, not those of the server's creation.
        """
        with self.factory() as db:
            server = create_authorization_server(db, host_profile=profile)
            self.log.clear()
            answer = call(server)
            if self.before_commit is not None:
                self.before_commit()
            db.commit()
            return answer

    def ask(self, profile: str, form: dict[str, str]) -> Any:
        """The token answer of a server for ``profile``: ``status_code``, ``body``, ``headers``."""
        request = self._request(profile, "/api/v1/oauth/token", {}, form)
        return self._run(profile, lambda server: server.create_token_response(request))

    def exchange(self, profile: str, code: str, client: str | None = None, **form: str) -> Any:
        return self.ask(
            profile,
            {
                "grant_type": AUTHORIZATION_CODE,
                "client_id": client or client_id_of("web", profile),
                "code": code,
                "redirect_uri": CALLBACK,
                "code_verifier": VERIFIER,
                **form,
            },
        )

    def refresh(self, profile: str, token: str, client: str | None = None, **form: str) -> Any:
        return self.ask(
            profile,
            {
                "grant_type": REFRESH_TOKEN,
                "client_id": client or client_id_of("web", profile),
                "refresh_token": token,
                **form,
            },
        )

    def poll(self, device_code: str) -> Any:
        """A poll at the default profile, the one that offers the device grant."""
        return self.ask(
            "default",
            {
                "grant_type": DEVICE_CODE,
                "client_id": client_id_of("device"),
                "device_code": device_code,
            },
        )

    def client_state(self, client_id: str) -> str:
        """The digest a page of the client carries; any text for a client without a row."""
        with self.factory() as db:
            client = db.scalar(select(OAuth2Client).where(OAuth2Client.client_id == client_id))
            return "no-such-client" if client is None else client_state_digest(client)

    def approve(
        self,
        profile: str,
        *,
        consent: tuple[datetime | None, str | None] | None = None,
        **query: str,
    ) -> Any:
        """The answer to an approved authorization request; its ``location`` has the code.

        ``consent``: when the page was opened and the client state it showed. Without
        it an additional profile gets a page opened a second ago (#3413).
        """
        parameters = {
            "response_type": "code",
            "client_id": client_id_of("web", profile),
            "redirect_uri": CALLBACK,
            "state": "client-state",
            "scope": SCOPE,
            "code_challenge": create_s256_code_challenge(VERIFIER),
            "code_challenge_method": "S256",
            **query,
        }
        request = self._request(profile, "/api/v1/oauth/authorize", parameters, {})
        user = _OAuthUser(user_id=USER_ID, email="user@example.test", session_id=SESSION_ID)
        if consent is None and profile != "default":
            consent = (
                utcnow().replace(microsecond=0) - timedelta(seconds=1),
                self.client_state(parameters["client_id"]),
            )
        if consent is not None:
            user.consent_opened_at, user.consent_client_state = consent
        return self._run(
            profile, lambda server: server.create_authorization_response(request, grant_user=user)
        )

    # --- the revocation endpoint ------------------------------------------------------

    def revoke(self, profile: str, token: str, client: str | None = None, **form: str) -> Response:
        """The answer of ``/revoke`` on the host of ``profile``.

        The route reads ``oauth_routes.get_sync_session``. ``HOSTS`` names the
        issuer host of an additional profile, the one that serves it (#3411).
        """
        app = FastAPI()
        app.include_router(oauth_routes.router, prefix="/api/v1")
        self.log.clear()
        return TestClient(app, base_url=f"https://{HOSTS[profile]}").post(
            "/api/v1/oauth/revoke",
            data={"client_id": client or client_id_of("web", profile), "token": token, **form},
        )


def page_token(
    client: OAuth2Client,
    url: str,
    *,
    session_id: str,
    user_id: str,
    profile: str = "second",
    opened_at: int | None = None,
) -> str:
    """The token of a consent page of an additional profile, for an answer sent to ``url``.

    For an answer that no page was opened for, or whose page is of no interest.
    ``opened_at``: seconds since the epoch, else now.
    """
    state = ConsentState(
        session_id=session_id,
        user_id=user_id,
        host_profile=profile,
        client_id=client.client_id,
        client_state=client_state_digest(client),
        parameters=request_parameters_digest(parse_qsl(urlsplit(url).query, True)),
    )
    return consent_state_token(
        state, opened_at=consent_page_time() if opened_at is None else opened_at
    )


def own_resource(profile: str) -> str | None:
    """The audience a seeded code or token of ``profile`` carries."""
    return None if profile == "default" else profile_mcp_resource_identifier(profile)


def add_access(db: Session, profile: str, state: str = "active", user_id: str = USER_ID) -> None:
    db.add(
        AccountHostProfile(
            id=uuid.uuid4(),
            user_id=user_id,
            host_profile=profile,
            state=state,
            started_via="operator",
        )
    )


def configure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings of the tests, and a browser session that is still signed in."""
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", ORIGIN)
    monkeypatch.setattr(settings, "oauth_pkce_required", True)
    monkeypatch.setattr(settings, "google_connected_apps_redirect_uris", KEPT_CALLBACK)
    monkeypatch.setattr(settings, "oauth_surface_audience_clients", "")
    monkeypatch.setattr(oauth2_server, "browser_session_is_live", lambda *_args: True)
    monkeypatch.setattr(oauth_routes, "browser_session_is_live", lambda *_args: True)


def seed(factory: sessionmaker) -> None:
    """The account, its clients and its access rows."""
    with factory() as db:
        db.merge(OAuthTokenStorage(id=1, mode="hashed"))
        db.add(User(user_id=USER_ID, email="user@example.test", role="user"))
        db.add_all(_client(role, profile) for profile in HOSTS for role in ROLES)
        db.flush()
        for profile in HOSTS:
            if profile != "default":
                add_access(db, profile)
        db.commit()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> Iterator[OAuthRows]:
    """``OAuthRows`` on an SQLite database of its own; the routes use it too."""
    configure(monkeypatch)
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for model in (
        User,
        Workspace,
        OAuth2Client,
        *ROW_MODELS,
        OAuthTokenStorage,
        AuditLog,
        AccountHostProfile,
    ):
        model.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    seed(factory)
    monkeypatch.setattr(oauth_routes, "get_sync_session", factory)
    yield OAuthRows(factory, ModuleLog(monkeypatch), engine)
    engine.dispose()
