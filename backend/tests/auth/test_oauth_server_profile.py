"""The authorization server is created for a host profile (#3407).

The constructor and the factory take the profile as a required keyword, an id
without OAuth settings gets no server, and the profile decides which grants
are registered. The two routes that run the server hand on the profile of the
HTTP request.

An additional profile is reached by replacing the resolver's reader
(``tests/auth/_host_profiles.py``).
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from starlette.requests import Request
from structlog.testing import capture_logs

from api.main import app
from api.routes import oauth as oauth_routes
from auth.consent_csrf import consent_csrf_token
from auth.oauth2_server import (
    _DEFAULT_GRANT_TYPES,
    AuthorizationCodeGrant,
    DeviceAuthorizationGrant,
    OAuth2AuthorizationServer,
    RefreshTokenGrant,
    S256CodeChallenge,
    create_authorization_server,
)
from auth.oauth_profile import DEVICE_CODE, oauth_profile
from auth.starlette_oauth2_request import StarletteOAuth2Request
from config.host_profiles import HostProfile
from config.settings import get_settings
from models.auth import OAuth2Client
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth._oauth_server_layer import page_token

CLIENT_ID = "server-profile-client"
REDIRECT_URI = "https://app.example.test/callback"
SESSION_ID = "sid-server-profile"

#: The states of a deployment: no entry, and one entry that is not enabled.
STATES = [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]


@pytest.fixture(autouse=True)
def _pkce_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "oauth_pkce_required", True)


def _request(
    host: str, path: str, *, query: dict[str, str] | None = None, form: dict[str, str]
) -> Request:
    """A form POST to ``host`` as the application's routes receive it."""
    body = urlencode(form).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "scheme": "https",
            "method": "POST",
            "path": path,
            "server": (host, 443),
            "client": ("192.0.2.10", 50000),
            "query_string": urlencode(query or {}).encode(),
            "headers": [
                (b"host", host.encode()),
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"content-length", str(len(body)).encode()),
            ],
        },
        receive,
    )


# --- the signatures ---------------------------------------------------------------


@pytest.mark.parametrize(
    "function",
    [
        OAuth2AuthorizationServer.__init__,
        create_authorization_server,
        oauth_routes._run_oauth_sync,
    ],
    ids=["constructor", "factory", "sync runner"],
)
def test_the_profile_is_a_required_keyword(function: Callable[..., Any]) -> None:
    parameter = inspect.signature(function).parameters["host_profile"]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


# --- the constructor --------------------------------------------------------------


@pytest.mark.parametrize(
    ("host_profile", "profiles"),
    [("nope", ()), ("", ()), ("listed", (LISTED,))],
    ids=["unknown", "empty string", "listed"],
)
def test_no_server_for_an_id_without_oauth_settings(
    monkeypatch: pytest.MonkeyPatch, host_profile: str, profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(monkeypatch, *profiles)
    session = MagicMock()

    with pytest.raises(ValueError, match="^No OAuth settings for this host profile$"):
        OAuth2AuthorizationServer(session, host_profile=host_profile)

    assert session.mock_calls == []


@pytest.mark.parametrize("profiles", STATES)
def test_the_default_profile_registers_the_three_grants_as_before(
    monkeypatch: pytest.MonkeyPatch, profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(monkeypatch, *profiles)

    with capture_logs() as logs:
        wrapper = create_authorization_server(MagicMock(), host_profile="default")

    registered = wrapper.server._token_grants
    assert [grant for grant, _ in registered] == [
        AuthorizationCodeGrant,
        RefreshTokenGrant,
        DeviceAuthorizationGrant,
    ]
    assert [type(extension) for extension in registered[0][1]] == [S256CodeChallenge]
    assert logs == [
        {
            "event": "oauth2_server_initialized",
            "grants": [
                "authorization_code",
                "refresh_token",
                "urn:ietf:params:oauth:grant-type:device_code",
            ],
            "pkce_required": True,
            "log_level": "info",
        }
    ]
    assert wrapper.host_profile == wrapper.server.host_profile == "default"


def test_an_additional_profile_offers_code_and_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)

    with capture_logs() as logs:
        wrapper = create_authorization_server(MagicMock(), host_profile="second")

    registered = wrapper.server._token_grants
    assert [grant for grant, _ in registered] == [AuthorizationCodeGrant, RefreshTokenGrant]
    assert [type(extension) for extension in registered[0][1]] == [S256CodeChallenge]
    assert logs == [
        {
            "event": "oauth2_server_initialized",
            "grants": ["authorization_code", "refresh_token"],
            "pkce_required": True,
            "log_level": "info",
        }
    ]
    assert wrapper.host_profile == wrapper.server.host_profile == "second"


def _device_poll(host: str) -> Request:
    form = {"grant_type": DEVICE_CODE, "device_code": "unknown", "client_id": CLIENT_ID}
    request = _request(host, "/api/v1/oauth/token", form=form)
    request.state.form_data = form
    request.state.form_items = list(form.items())
    return request


def test_the_device_grant_type_is_unsupported_on_an_additional_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    session = MagicMock()
    server = create_authorization_server(session, host_profile="second")

    answer = server.create_token_response(_device_poll("second.example.org"))

    assert answer.status_code == 400
    assert answer.body == {"error": "unsupported_grant_type"}
    # Answered before a client is read.
    assert session.mock_calls == []


def test_the_device_grant_type_reaches_the_client_lookup_on_the_default_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = None
    server = create_authorization_server(session, host_profile="default")

    answer = server.create_token_response(_device_poll("testserver"))

    assert answer.body["error"] == "invalid_client"
    session.query.assert_called_once_with(OAuth2Client)


def test_the_default_grant_types_are_the_default_profiles() -> None:
    profile = oauth_profile("default")

    assert profile is not None
    assert _DEFAULT_GRANT_TYPES == profile.grant_types


# --- the sync runner --------------------------------------------------------------


def test_the_sync_runner_creates_the_server_for_the_given_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = MagicMock()
    factory = MagicMock()

    def _no_resolver(_scope: Any) -> str:
        raise AssertionError("the runner is given the profile")

    monkeypatch.setattr(oauth_routes, "get_sync_session", lambda: session)
    monkeypatch.setattr(oauth_routes, "create_authorization_server", factory)
    monkeypatch.setattr(oauth_routes, "request_profile_id", _no_resolver)

    answer = oauth_routes._run_oauth_sync(
        "create_token_response", "the request", host_profile="second"
    )

    factory.assert_called_once_with(session, host_profile="second")
    run = factory.return_value.create_token_response
    run.assert_called_once_with("the request")
    assert answer is run.return_value


def test_the_sync_runner_does_not_name_the_resolver() -> None:
    tree = ast.parse(textwrap.dedent(inspect.getsource(oauth_routes._run_oauth_sync)))

    assert not [
        node
        for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id == "request_profile_id")
        or (isinstance(node, ast.Attribute) and node.attr == "request_profile_id")
    ]


# --- the routes -------------------------------------------------------------------

TOKEN_FORM = {"grant_type": "refresh_token", "refresh_token": "value", "client_id": CLIENT_ID}
CONSENT_QUERY = {
    "response_type": "code",
    "client_id": CLIENT_ID,
    "redirect_uri": REDIRECT_URI,
    "state": "s",
}


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, dict[str, Any]]]:
    """Every run of the authorization server: ``(action, request, keywords)``."""
    recorded: list[tuple[str, Any, dict[str, Any]]] = []

    def run(action: str, request: Any, **kwargs: Any) -> Any:
        recorded.append((action, request, kwargs))
        if action == "create_token_response":
            return 200, {"access_token": "value"}, []
        return SimpleNamespace(location=f"{REDIRECT_URI}?code=value&state=s")

    monkeypatch.setattr(oauth_routes, "_run_oauth_sync", run)
    return recorded


@pytest.fixture
def consent(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], tuple[Any, dict[str, str]]]:
    """Put a signed-in account and a client of a profile in place; gives the user and the form."""

    def prepare(row_profile: str | None) -> tuple[Any, dict[str, str]]:
        client = OAuth2Client(
            client_id=CLIENT_ID,
            client_secret_hash="",
            client_name="Server Profile Client",
            redirect_uris=[REDIRECT_URI],
            grant_types=["authorization_code"],
            response_types=["code"],
            scope="memory:read",
            token_endpoint_auth_method="none",
        )
        client.host_profile = row_profile
        session = MagicMock()
        session.query.return_value.filter_by.return_value.first.return_value = client
        user = SimpleNamespace(user_id="u-1", email="user@example.test", session_id=SESSION_ID)
        monkeypatch.setattr(oauth_routes, "get_sync_session", lambda: session)
        monkeypatch.setattr(oauth_routes, "get_current_user_from_session", lambda _request: user)
        monkeypatch.setattr(oauth_routes, "_consent_is_new", lambda *_args: False)
        monkeypatch.setattr(oauth_routes, "_save_consent_default_context", AsyncMock())
        token = consent_csrf_token(SESSION_ID)
        if row_profile is not None:
            url = f"/api/v1/oauth/authorize?{urlencode(CONSENT_QUERY)}"
            token = page_token(
                client, url, session_id=SESSION_ID, user_id="u-1", profile=row_profile
            )
        return user, {"confirm": "yes", "csrf_token": token}

    return prepare


@pytest.mark.parametrize("profiles", STATES)
def test_the_token_route_hands_on_the_default_profile(
    monkeypatch: pytest.MonkeyPatch, runs: list[Any], profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(monkeypatch, *profiles)

    answer = TestClient(app, base_url="https://testserver").post(
        "/api/v1/oauth/token", data=TOKEN_FORM
    )

    assert answer.status_code == 200
    [(action, _request_seen, keywords)] = runs
    assert action == "create_token_response"
    assert keywords == {"host_profile": "default"}


async def test_the_token_route_hands_on_the_profile_of_the_request(
    monkeypatch: pytest.MonkeyPatch, runs: list[Any]
) -> None:
    use_profiles(monkeypatch, SECOND)
    request = _request("second.example.org", "/api/v1/oauth/token", form=TOKEN_FORM)

    answer = await oauth_routes.oauth_token(request)

    assert answer.status_code == 200
    assert runs == [("create_token_response", request, {"host_profile": "second"})]


@pytest.mark.parametrize("profiles", STATES)
def test_the_consent_hands_on_the_default_profile(
    monkeypatch: pytest.MonkeyPatch,
    runs: list[Any],
    consent: Callable[[str | None], tuple[Any, dict[str, str]]],
    profiles: tuple[HostProfile, ...],
) -> None:
    use_profiles(monkeypatch, *profiles)
    user, form = consent(None)

    answer = TestClient(app, base_url="https://testserver").post(
        "/api/v1/oauth/authorize", params=CONSENT_QUERY, data=form, follow_redirects=False
    )

    assert answer.status_code == 303
    [(action, _request_seen, keywords)] = runs
    assert action == "create_authorization_response"
    assert keywords == {"host_profile": "default", "grant_user": user}


async def test_the_consent_hands_on_the_profile_of_the_request(
    monkeypatch: pytest.MonkeyPatch,
    runs: list[Any],
    consent: Callable[[str | None], tuple[Any, dict[str, str]]],
) -> None:
    use_profiles(monkeypatch, SECOND)
    user, form = consent("second")
    request = _request(
        "second.example.org", "/api/v1/oauth/authorize", query=CONSENT_QUERY, form=form
    )

    answer = await oauth_routes.oauth_authorize_post(request, BackgroundTasks())

    assert answer.status_code == 303
    [(action, seen, keywords)] = runs
    assert action == "create_authorization_response"
    assert isinstance(seen, StarletteOAuth2Request)
    assert keywords == {"host_profile": "second", "grant_user": user}
    assert user.consent_opened_at is not None
    assert len(user.consent_client_state) == 64
