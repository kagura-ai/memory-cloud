"""An OAuth client of another host profile is answered as an unknown id (#3406).

Every request is made for three clients on the default host, with one listed
entry in ``HOST_PROFILES``:

- ``FOREIGN``: a stored client whose row names ``second``;
- ``PARKED``: a deployment-defined client whose entry names ``listed``;
- ``UNKNOWN``: an id no row has.

The first two register the redirect URI, the scope and the secret the request
sends. The three answers are equal once the requested id is replaced: status,
body, headers, log lines and statements. No secret and no redirect URI is
checked, and the stored rows stay as they are.

The rows live in an in-memory SQLite database whose statements are recorded.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request
from structlog.testing import capture_logs

from api.main import app
from api.routes import oauth as oauth_routes
from auth.consent_csrf import consent_csrf_token
from auth.dependencies import require_session_auth
from auth.deployment_clients import DEPLOYMENT_PROVIDER, DEPLOYMENT_SECRET_PLACEHOLDER
from config.host_profiles import HostProfile
from config.oauth_deployment_clients import DeploymentClient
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
from tests.auth._host_profiles import LISTED, use_profiles
from utils.datetime import utcnow

FOREIGN = "client-of-second"
PARKED = "client-of-listed"
UNKNOWN = "client-without-a-row"
THREE = (UNKNOWN, FOREIGN, PARKED)
#: The clients of the default profile: a stored one, and a deployment-defined
#: one whose entry names no profile.
STORED = "client-of-default"
CONFIGURED = "configured-client"

CALLBACK = "https://client.example.test/callback"
LOOPBACK = "http://localhost:43110/callback"
SCOPE = "memory:read memory:write"
SECRET = "client-secret-of-the-profile-routes"
DIGEST = hashlib.sha256(SECRET.encode()).hexdigest()
USER_ID = "profile-routes-user"
SESSION_ID = "sid-profile-routes"
EMAIL = "user@example.test"
TOKEN_VALUE = "a-token-value"

#: The states of a deployment: no entry, and one entry that is not enabled.
STATES = [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]


@dataclass
class Answer:
    status: int
    body: str
    headers: dict[str, str]
    logs: list[Any]
    statements: list[str] = field(default_factory=list)


@dataclass
class World:
    """The application over the recorded database, and its clients."""

    api: TestClient
    factory: sessionmaker
    statements: list[str]
    monkeypatch: pytest.MonkeyPatch

    def store_clients(self, method: str = "client_secret_post") -> None:
        """Store the four clients, each authenticated by ``method``, and configure two."""
        entries = {
            client_id: DeploymentClient(
                client_id=client_id,
                client_name="Example Connector",
                redirect_uris=(CALLBACK, LOOPBACK),
                token_endpoint_auth_method=method,
                client_secret_sha256=DIGEST,
                scope=SCOPE,
                **profile,
            )
            for client_id, profile in {PARKED: {"host_profile": "listed"}, CONFIGURED: {}}.items()
        }
        self.monkeypatch.setattr(
            "auth.deployment_clients.configured_deployment_client", entries.get
        )
        system = {"client_secret_hash": DEPLOYMENT_SECRET_PLACEHOLDER, "owner_id": None}
        with self.factory() as db:
            for client_id, profile, columns in (
                (FOREIGN, "second", {}),
                (STORED, None, {}),
                (PARKED, "listed", {**system, "provider": DEPLOYMENT_PROVIDER}),
                (CONFIGURED, None, {**system, "provider": DEPLOYMENT_PROVIDER}),
            ):
                row = OAuth2Client(
                    **{
                        "client_id": client_id,
                        "client_name": "OAuth client",
                        "client_secret_hash": "" if method == "none" else DIGEST,
                        "owner_id": USER_ID,
                        "redirect_uris": [CALLBACK, LOOPBACK],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                        "scope": SCOPE,
                        "token_endpoint_auth_method": method,
                        "provider": "custom",
                        **columns,
                    }
                )
                row.host_profile = profile
                db.add(row)
            db.commit()
        self.statements.clear()

    def rows(self) -> list[dict[str, Any]]:
        """Every stored client, column by column."""
        columns = [column.key for column in inspect(OAuth2Client).column_attrs]
        with self.factory() as db:
            return [
                {name: getattr(row, name) for name in columns}
                for row in db.query(OAuth2Client).order_by(OAuth2Client.client_id)
            ]

    def answer(self, client_id: str, send: Callable[[str], Any]) -> Answer:
        """What ``send`` gets for ``client_id``, with the id replaced."""

        def plain(value: Any) -> Any:
            if isinstance(value, str):
                return value.replace(client_id, "<id>")
            if isinstance(value, dict):
                return {key: plain(item) for key, item in value.items()}
            return value

        self.statements.clear()
        with capture_logs() as logs:
            response = send(client_id)
        return Answer(
            status=response.status_code,
            body=plain(response.text),
            headers={
                name: plain(response.headers[name])
                for name in ("location", "cache-control", "www-authenticate")
                if name in response.headers
            },
            logs=[plain(entry) for entry in logs],
            statements=list(self.statements),
        )

    def shared_answer(self, send: Callable[[str], Any]) -> Answer:
        """The one answer of the three clients; nothing checked, nothing changed."""
        before = self.rows()
        checks = MagicMock(return_value=True)
        with self.monkeypatch.context() as patched:
            patched.setattr(OAuth2Client, "check_client_secret", checks.secret)
            patched.setattr(OAuth2Client, "check_redirect_uri", checks.redirect_uri)
            answers = {client_id: self.answer(client_id, send) for client_id in THREE}
        assert checks.mock_calls == []
        assert answers[FOREIGN] == answers[UNKNOWN]
        assert answers[PARKED] == answers[UNKNOWN]
        assert self.rows() == before
        return answers[UNKNOWN]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for model in (
        User,
        Workspace,
        OAuth2Client,
        OAuth2AuthorizationCode,
        OAuth2DeviceCode,
        OAuth2Token,
        OAuthTokenStorage,
        AuditLog,
    ):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(OAuthTokenStorage(id=1, mode="hashed"))
        db.add(User(user_id=USER_ID, email=EMAIL, name="User", role="user"))
        db.commit()
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(" ".join(statement.split()))

    user = SimpleNamespace(user_id=USER_ID, email=EMAIL, session_id=SESSION_ID)
    use_profiles(monkeypatch, LISTED)
    monkeypatch.setattr(oauth_routes, "get_sync_session", factory)
    monkeypatch.setattr(oauth_routes, "get_current_user_from_session", lambda _request: user)
    monkeypatch.setattr(oauth_routes, "increment_counter", AsyncMock(return_value=1))
    # The library refuses the OAuth endpoints over plain http.
    api = TestClient(app, base_url="https://testserver", follow_redirects=False)
    yield World(api=api, factory=factory, statements=statements, monkeypatch=monkeypatch)
    engine.dispose()


def _basic(client_id: str) -> dict[str, str]:
    credentials = base64.b64encode(f"{client_id}:{SECRET}".encode()).decode()
    return {"Authorization": f"Basic {credentials}"}


def _authorize_query(client_id: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "scope": SCOPE,
        "state": "client-state",
        "code_challenge": "x" * 43,
        "code_challenge_method": "S256",
    }


def _tables(answer: Answer) -> list[str]:
    """The table each statement reads or writes, all of them SELECT or INSERT."""
    return [
        statement.split(" FROM " if statement.startswith("SELECT ") else " INTO ")[1].split()[0]
        for statement in answer.statements
    ]


# --- the authorization page and the consent -------------------------------------------------


def _get_page(world: World) -> Callable[[str], Any]:
    return lambda client_id: world.api.get(
        "/api/v1/oauth/authorize", params=_authorize_query(client_id)
    )


def test_the_authorization_page_of_no_client(world: World) -> None:
    world.store_clients()
    answer = world.shared_answer(_get_page(world))
    assert answer.status == 404
    assert "Client not found" in answer.body
    assert _tables(answer) == ["oauth_clients"]


def test_the_consent_for_no_client(world: World) -> None:
    world.store_clients()
    run = MagicMock()
    world.monkeypatch.setattr(oauth_routes, "_run_oauth_sync", run)
    form = {"confirm": "yes", "csrf_token": consent_csrf_token(SESSION_ID)}

    answer = world.shared_answer(
        lambda client_id: world.api.post(
            "/api/v1/oauth/authorize", params=_authorize_query(client_id), data=form
        )
    )

    assert answer.status == 400
    assert "location" not in answer.headers
    assert [
        entry["event"]
        for entry in answer.logs
        if entry["event"].startswith("oauth_authorize_post_rejected_redirect_uri: client_id='<id>'")
    ]
    assert _tables(answer) == ["oauth_clients", "users"]
    run.assert_not_called()


def test_the_redirect_uri_check_is_made_within_the_profile(world: World) -> None:
    world.store_clients()

    def accepts(client_id: str, host_profile: str) -> bool:
        with world.factory() as db:
            return oauth_routes._validate_authorize_redirect_uri(
                db, client_id, CALLBACK, host_profile=host_profile
            )

    assert [accepts(client_id, "default") for client_id in THREE] == [False, False, False]
    # The profile decides, not the redirect URI.
    assert accepts(FOREIGN, "second") is True
    assert accepts(PARKED, "listed") is True
    assert accepts(STORED, "default") is True

    with world.factory() as db, pytest.raises(TypeError):
        oauth_routes._validate_authorize_redirect_uri(db, STORED, CALLBACK)  # type: ignore[call-arg]


def test_the_page_of_a_loopback_client_is_not_rendered_for_no_client(world: World) -> None:
    world.store_clients()
    request = Request(
        {
            "type": "http",
            "scheme": "https",
            "method": "POST",
            "path": "/api/v1/oauth/authorize",
            "server": ("testserver", 443),
            "query_string": b"",
            "headers": [(b"host", b"testserver")],
        }
    )

    def render(client_id: str) -> Any:
        return oauth_routes._render_loopback_interstitial(
            request, client_id, EMAIL, f"{LOOPBACK}?code=value&state=client-state"
        )

    for client_id in THREE:
        world.statements.clear()
        with capture_logs() as logs:
            assert render(client_id) is None
        # Not the answer to a failure, which writes a warning.
        assert logs == []
        assert len(world.statements) == 1

    page = render(STORED)
    assert page is not None
    assert page.status_code == 200
    assert LOOPBACK.encode() in page.body


# --- the device grant -----------------------------------------------------------------------


def _device_authorize(world: World) -> Callable[[str], Any]:
    return lambda client_id: world.api.post(
        "/api/v1/oauth/device/authorize", data={"client_id": client_id, "scope": SCOPE}
    )


def test_device_authorization_for_no_client(world: World) -> None:
    world.store_clients()
    answer = world.shared_answer(_device_authorize(world))
    assert answer.status == 400
    assert answer.body == '{"error":"invalid_client","error_description":"Unknown client_id"}'
    assert _tables(answer) == ["oauth_clients"]


def test_a_device_code_of_no_client_shows_no_name(world: World) -> None:
    world.store_clients()
    expires_at = utcnow() + timedelta(minutes=10)
    user_codes = {client_id: f"CODE000{number}" for number, client_id in enumerate(THREE)}
    with world.factory() as db:
        for client_id in THREE:
            db.add(
                OAuth2DeviceCode(
                    device_code=f"device-{client_id}",
                    user_code=user_codes[client_id],
                    client_id=client_id,
                    scope=SCOPE,
                    expires_at=expires_at,
                )
            )
        db.commit()

    def verify(client_id: str) -> Any:
        user_code = user_codes[client_id]
        response = world.api.post("/api/v1/oauth/device/verify", json={"user_code": user_code})
        return SimpleNamespace(
            status_code=response.status_code,
            text=response.text.replace(user_code, "<code>"),
            headers=response.headers,
        )

    answer = world.shared_answer(verify)
    assert answer.status == 200
    assert '"client_name":"Unknown"' in answer.body
    assert _tables(answer) == ["oauth_device_codes", "oauth_clients"]


# --- revocation, introspection and the token endpoint ------------------------------------------


def _with_credentials(
    world: World, path: str, method: str, form: dict[str, str]
) -> Callable[[str], Any]:
    """Send ``form`` to ``path`` with the credentials of ``method``."""

    def send(client_id: str) -> Any:
        if method == "client_secret_basic":
            return world.api.post(path, data=form, headers=_basic(client_id))
        credentials = {"client_id": client_id}
        if method == "client_secret_post":
            credentials["client_secret"] = SECRET
        return world.api.post(path, data={**form, **credentials})

    return send


@pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic"])
@pytest.mark.parametrize("path", ["revoke", "introspect"])
def test_the_endpoints_of_a_token_authenticate_no_client(
    world: World, path: str, method: str
) -> None:
    world.store_clients(method)
    answer = world.shared_answer(
        _with_credentials(world, f"/api/v1/oauth/{path}", method, {"token": TOKEN_VALUE})
    )
    assert answer.status == 401
    assert answer.body == (
        '{"error":"invalid_client","error_description":"Client authentication failed."}'
    )
    assert answer.headers["www-authenticate"].startswith("Basic ")
    assert _tables(answer) == ["oauth_clients"]


@pytest.mark.parametrize(
    ("method", "status"),
    [("client_secret_post", 400), ("client_secret_basic", 401), ("none", 400)],
)
@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_the_token_endpoint_authenticates_no_client(
    world: World, grant_type: str, method: str, status: int
) -> None:
    world.store_clients(method)
    form = {
        "grant_type": grant_type,
        "code": TOKEN_VALUE,
        "refresh_token": TOKEN_VALUE,
        "redirect_uri": CALLBACK,
        "code_verifier": "x" * 43,
    }
    answer = world.shared_answer(_with_credentials(world, "/api/v1/oauth/token", method, form))
    assert answer.status == status
    assert '"invalid_client"' in answer.body.replace(" ", "")
    lines = [entry["event"] for entry in answer.logs if entry["event"].startswith("query_client")]
    assert lines
    assert set(lines) == {"query_client: client_id=<unknown>, found=False"}
    assert set(_tables(answer)) == {"oauth_clients"}


# --- the clients of the default profile ----------------------------------------------------------


@pytest.mark.parametrize("profiles", STATES)
@pytest.mark.parametrize("client_id", [STORED, CONFIGURED])
def test_a_client_of_the_default_profile_is_answered_as_before(
    world: World, client_id: str, profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(world.monkeypatch, *profiles)
    world.monkeypatch.setattr(
        oauth_routes, "_consent_default_context_choices", AsyncMock(return_value=([], ""))
    )
    world.store_clients()

    page = world.answer(client_id, _get_page(world))
    assert page.status == 200
    assert 'name="csrf_token"' in page.body

    device = world.answer(client_id, _device_authorize(world))
    if client_id == STORED:
        assert device.status == 200
    else:
        assert device.status == 400
        assert '"error":"unauthorized_client"' in device.body

    unknown_token = world.answer(
        client_id,
        _with_credentials(
            world, "/api/v1/oauth/introspect", "client_secret_post", {"token": TOKEN_VALUE}
        ),
    )
    assert (unknown_token.status, unknown_token.body) == (200, '{"active":false}')


# --- the client routes ------------------------------------------------------------------------------

#: Route -> its method, what follows the client id in its path, and its body.
CLIENT_ROUTES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "get": ("GET", "", {}),
    "update": ("PUT", "", {"json": {"client_name": "Renamed client"}}),
    "hide": ("POST", "/hide", {}),
    "regenerate": ("POST", "/regenerate-secret", {}),
    "delete": ("DELETE", "", {}),
}


@pytest.fixture
def client_route(world: World) -> Iterator[Callable[[str], Callable[[str], Any]]]:
    """Send a client route as the account that owns the stored clients."""
    account = {"user_id": USER_ID, "email": EMAIL}
    app.dependency_overrides[require_session_auth] = lambda: account
    world.monkeypatch.setattr(oauth_routes, "get_current_user_id", lambda _request: USER_ID)

    def route(name: str) -> Callable[[str], Any]:
        method, path, kwargs = CLIENT_ROUTES[name]
        return lambda client_id: world.api.request(
            method, f"/api/v1/oauth/clients/{client_id}{path}", **kwargs
        )

    yield route
    app.dependency_overrides.pop(require_session_auth, None)


@pytest.mark.parametrize("name", CLIENT_ROUTES)
def test_a_client_route_finds_no_client(
    world: World, client_route: Callable[[str], Callable[[str], Any]], name: str
) -> None:
    world.store_clients()
    commits = MagicMock()
    event.listen(world.factory.kw["bind"], "commit", commits)

    answer = world.shared_answer(client_route(name))

    assert answer.status == 404
    assert '"message":"OAuth2 client not found: <id>"' in answer.body
    assert _tables(answer) == ["oauth_clients"]
    commits.assert_not_called()
    # The recorder does see the commit of a change.
    if name != "get":
        world.answer(STORED, client_route(name))
        commits.assert_called_once()


@pytest.mark.parametrize("profiles", STATES)
def test_the_client_routes_answer_for_the_default_profile_as_before(
    world: World,
    client_route: Callable[[str], Callable[[str], Any]],
    profiles: tuple[HostProfile, ...],
) -> None:
    use_profiles(world.monkeypatch, *profiles)
    world.store_clients()
    assert world.answer(STORED, client_route("get")).status == 200
    assert world.answer(CONFIGURED, client_route("get")).status == 403
