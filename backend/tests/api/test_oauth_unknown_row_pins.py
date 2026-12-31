"""What an unknown code or token is answered, as literals (#3407).

``UNKNOWN_ANSWERS`` and ``UNKNOWN_EVENTS`` are recorded through the routes:
the status and body, and the lines ``auth.oauth2_server`` and
``api.routes.oauth`` log. ``UNKNOWN_GRANT_ANSWERS`` and
``UNKNOWN_GRANT_EVENTS`` are recorded at the authorization server itself,
which logs none of the lines of the route around it. Both states of a
deployment record the same: no ``HOST_PROFILES`` entry, and one entry that is
not enabled.

The literals are never edited to follow a change.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import oauth as oauth_routes
from auth.oauth_profile import AUTHORIZATION_CODE, DEVICE_CODE, REFRESH_TOKEN
from config.host_profiles import HostProfile
from tests.auth._host_profiles import LISTED, use_profiles
from tests.auth._oauth_server_layer import (
    CALLBACK,
    CLIENT_SECRET,
    SESSION_ID,
    UNKNOWN_USER_CODE,
    UNKNOWN_VALUE,
    USER_ID,
    VERIFIER,
    OAuthRows,
    client_id_of,
    rows,  # noqa: F401 - a fixture
)
from tests.integration._oauth_profile_pins import EXPECTED

STATES = [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]

#: What a client presents: the code, the device code or the token, and the user code.
Ask = Callable[[TestClient, str], Any]


def _token(api: TestClient, **form: str) -> Any:
    return api.post("/api/v1/oauth/token", data=form)


def _confirm(api: TestClient, user_code: str, approve: bool) -> Any:
    return api.post(
        "/api/v1/oauth/device/confirm", json={"user_code": user_code, "approve": approve}
    )


def _revoke(api: TestClient, token: str, hint: str) -> Any:
    return api.post(
        "/api/v1/oauth/revoke",
        data={"client_id": client_id_of("web"), "token": token, "token_type_hint": hint},
    )


#: One request per path that reads a row by a value the client presents.
REQUESTS: dict[str, Ask] = {
    "code": lambda api, value: _token(
        api,
        grant_type=AUTHORIZATION_CODE,
        client_id=client_id_of("web"),
        code=value,
        redirect_uri=CALLBACK,
        code_verifier=VERIFIER,
    ),
    "refresh": lambda api, value: _token(
        api, grant_type=REFRESH_TOKEN, client_id=client_id_of("web"), refresh_token=value
    ),
    "device_code": lambda api, value: _token(
        api, grant_type=DEVICE_CODE, client_id=client_id_of("device"), device_code=value
    ),
    "verify": lambda api, value: api.post("/api/v1/oauth/device/verify", json={"user_code": value}),
    "confirm_approve": lambda api, value: _confirm(api, value, True),
    "confirm_deny": lambda api, value: _confirm(api, value, False),
    "introspect": lambda api, value: api.post(
        "/api/v1/oauth/introspect",
        data={
            "client_id": client_id_of("secret"),
            "client_secret": CLIENT_SECRET,
            "token": value,
        },
    ),
    "revoke_access": lambda api, value: _revoke(api, value, "access_token"),
    "revoke_refresh": lambda api, value: _revoke(api, value, "refresh_token"),
}
_USER_CODE_REQUESTS = ("verify", "confirm_approve", "confirm_deny")


def _recorded(case: str) -> tuple[int, Any]:
    """The answer ``_oauth_profile_pins`` holds for the same request."""
    return EXPECTED[case].status, EXPECTED[case].body


UNKNOWN_ANSWERS: dict[str, tuple[int, Any]] = {
    "code": _recorded("code_exchange_unknown_code"),
    "refresh": _recorded("refresh_unknown_token"),
    "device_code": _recorded("device_poll_unknown_code"),
    "verify": _recorded("device_verify_unknown_code"),
    "confirm_approve": _recorded("device_confirm_unknown_code"),
    "confirm_deny": (
        404,
        {"error": "HTTP-404", "message": "Invalid user code", "details": {}},
    ),
    "introspect": _recorded("introspect_unknown_token"),
    "revoke_access": _recorded("revoke_unknown_token"),
    "revoke_refresh": _recorded("revoke_unknown_token"),
}

UNKNOWN_EVENTS: dict[str, list[str]] = {
    "code": [
        "token_request",
        "oauth2_server_initialized",
        "query_client: client_id=<web>, found=True",
        "oauth2_handle_response",
        "token_response_obj",
    ],
    "refresh": [
        "token_request",
        "oauth2_server_initialized",
        "query_client: client_id=<web>, found=True",
        "oauth2_handle_response",
        "token_response_obj",
    ],
    "device_code": [
        "token_request",
        "oauth2_server_initialized",
        "query_client: client_id=<device>, found=True",
        "oauth2_handle_response",
        "token_response_obj",
    ],
    "verify": [],
    "confirm_approve": [],
    "confirm_deny": [],
    "introspect": ["oauth_introspect"],
    "revoke_access": [],
    "revoke_refresh": [],
}

UNKNOWN_GRANT_ANSWERS: dict[str, tuple[int, Any]] = {
    "code": (
        400,
        {"error": "invalid_grant", "error_description": "Invalid 'code' in request."},
    ),
    "refresh": (400, {"error": "invalid_grant"}),
    "device_code": (
        400,
        {"error": "invalid_request", "error_description": "Invalid 'device_code' in payload"},
    ),
}

UNKNOWN_GRANT_EVENTS: dict[str, list[str]] = {
    "code": ["query_client: client_id=<web>, found=True", "oauth2_handle_response"],
    "refresh": ["query_client: client_id=<web>, found=True", "oauth2_handle_response"],
    "device_code": ["query_client: client_id=<device>, found=True", "oauth2_handle_response"],
}


@pytest.fixture
def api(rows: OAuthRows, monkeypatch: pytest.MonkeyPatch) -> TestClient:  # noqa: F811
    """The application on the default host, with a signed-in account where one is asked for."""
    user = {"user_id": USER_ID, "session_id": SESSION_ID}
    monkeypatch.setattr(oauth_routes, "_get_user_from_session", lambda _request: user)
    monkeypatch.setattr(oauth_routes, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(oauth_routes, "schedule_security_notification", MagicMock())
    return TestClient(app, base_url="https://testserver")


@pytest.mark.parametrize("profiles", STATES)
@pytest.mark.parametrize("path", REQUESTS)
def test_an_unknown_value_at_a_route(
    api: TestClient,
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    sign_in_sink: Any,
    path: str,
    profiles: tuple[HostProfile, ...],
) -> None:
    use_profiles(monkeypatch, *profiles)
    rows.code()
    rows.device()
    rows.token()
    before = rows.counts()
    rows.log.clear()

    value = UNKNOWN_USER_CODE if path in _USER_CODE_REQUESTS else UNKNOWN_VALUE
    answer = REQUESTS[path](api, value)

    assert (answer.status_code, answer.json()) == UNKNOWN_ANSWERS[path]
    assert rows.log.events() == UNKNOWN_EVENTS[path]
    assert rows.counts() == before
    if path == "introspect":
        (line,) = rows.log.named("oauth_introspect")
        assert (line["active"], line["reason"]) == (False, "not_found")
    # The sign-in record of a device code nobody can decide.
    refused = [(row.user_id, row.user_metadata["reason"]) for row in sign_in_sink.rows]
    assert refused == ([(USER_ID, "invalid_user_code")] if path.startswith("confirm") else [])


GRANT_REQUESTS: dict[str, Callable[[OAuthRows, str], Any]] = {
    "code": lambda oauth, value: oauth.exchange("default", value),
    "refresh": lambda oauth, value: oauth.refresh("default", value),
    "device_code": lambda oauth, value: oauth.poll(value),
}


@pytest.mark.parametrize("profiles", STATES)
@pytest.mark.parametrize("kind", GRANT_REQUESTS)
def test_an_unknown_value_at_the_authorization_server(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    profiles: tuple[HostProfile, ...],
) -> None:
    use_profiles(monkeypatch, *profiles)
    before = rows.counts()

    answer = GRANT_REQUESTS[kind](rows, UNKNOWN_VALUE)

    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS[kind]
    assert rows.log.events() == UNKNOWN_GRANT_EVENTS[kind]
    assert rows.counts() == before
