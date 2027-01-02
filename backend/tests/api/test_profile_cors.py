"""The CORS answers on an additional host profile (#3426).

A page of the profile's own two origins may call the listed routes, without
credentials. ``CORS_ORIGINS`` describes the default host and has no effect here. The
whole application is asked; what a request reads is recorded. The default host is in
``test_cors_default_host_pins.py``.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import api.main as main
from api.middleware.profile_cors import ProfileCORSMiddleware
from auth.profile_routes import PROFILE_ROUTE_PATTERNS, PROFILE_ROUTES
from auth.session import SESSION_COOKIE_NAME
from config.host_profiles import HostProfile
from config.settings import get_settings
from tests.auth._host_profiles import (
    SECOND,
    SECOND_GOOGLE,
    THIRD,
    recording_store,
    use_google_clients,
    use_profiles,
)
from tests.auth.test_oauth_surface_table import SPLIT
from tests.auth.test_profile_routes import GRANT_ID, with_ids
from tests.integration._oauth_profile_pins import AsyncRedisRecorder
from tests.mcp_server.test_mcp_host_profile_pins import INITIALIZE

MAIN = "second.example.org"
WWW = "www.second.example.org"
BASE = f"https://{MAIN}"
ISSUER = f"https://{WWW}"
PORTS = replace(SPLIT, base_url=f"{BASE}:8443", oauth_issuer=f"{ISSUER}:9443")
#: The origin of the default web UI, and one that ``MCP_ALLOWED_ORIGINS`` names.
WEB_UI = "https://memory.example.com"
TOOL = "https://tools.example.com"
#: What ``CORS_ORIGINS`` held when the application was imported.
LISTED_ORIGIN = get_settings().cors_origins_list[0]
METADATA = "/.well-known/oauth-protected-resource/mcp"
CREDENTIALS = {"cookie": f"{SESSION_COOKIE_NAME}=a-session", "authorization": "Bearer a-token"}
UNKNOWN = b'{"error":"HTTP-404","message":"Not Found","details":{}}'


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The whole application; the sessions, statements and Redis commands are recorded."""
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", WEB_UI)
    monkeypatch.setattr(settings, "mcp_allowed_origins", TOOL)
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)
    state = SimpleNamespace(opened=[])

    def no_session() -> Any:
        state.opened.append("session")
        raise AssertionError("no database session expected")

    monkeypatch.setattr("db.base._get_session_factory", no_session)
    sessions, store = recording_store(monkeypatch, 3600)
    monkeypatch.setattr(main, "_session_middleware_manager", sessions)
    redis = AsyncRedisRecorder()
    monkeypatch.setattr("db.redis.get_redis_client", lambda: redis)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    use_profiles(monkeypatch, SPLIT, THIRD)

    def send(host: str, method: str, path: str, origin: str | None = None, **headers: str) -> Any:
        # No lifespan: a client that is not entered starts none.
        client = TestClient(main.app, base_url=f"http://{host}")
        if origin is not None:
            headers["origin"] = origin
        body = INITIALIZE if method == "POST" else None
        return client.request(method, path, headers=headers, json=body, follow_redirects=False)

    def preflight(
        host: str, path: str, origin: str, method: str, asked: str | None = None, **headers: str
    ) -> Any:
        headers["access-control-request-method"] = method
        if asked is not None:
            headers["access-control-request-headers"] = asked
        return send(host, "OPTIONS", path, origin, **headers)

    state.send = send
    state.preflight = preflight
    state.touched = lambda: [*state.opened, *store.commands, *redis.commands]
    return state


def _cors(answer: Any) -> dict[str, str]:
    return {k: v for k, v in answer.headers.items() if k.startswith("access-control-")}


def _names(answer: Any, header: str) -> list[str]:
    return [name.strip() for name in answer.headers[header].split(",")]


# --- the origins --------------------------------------------------------------------------------

ONE_HOST, TWO_HOSTS, TWO_PORTS = "one-host", "two-hosts", "two-ports"
ENTRIES: dict[str, HostProfile] = {ONE_HOST: SECOND, TWO_HOSTS: SPLIT, TWO_PORTS: PORTS}
ALLOWED = [
    (ONE_HOST, BASE),
    (TWO_HOSTS, BASE),
    (TWO_HOSTS, ISSUER),
    (TWO_PORTS, f"{BASE}:8443"),
    (TWO_PORTS, f"{ISSUER}:9443"),
]
ELSEWHERE = ["https://third.example.net", LISTED_ORIGIN, WEB_UI, TOOL, "null"]
NOT_ALLOWED = [
    # A host of the entry that is neither of its two origins.
    (ONE_HOST, ISSUER),
    (TWO_HOSTS, f"{BASE}:8443"),
    (TWO_HOSTS, f"http://{MAIN}"),
    # The same host without its port, or with the port of the other origin.
    (TWO_PORTS, BASE),
    (TWO_PORTS, ISSUER),
    (TWO_PORTS, f"{BASE}:9443"),
    (TWO_PORTS, f"{ISSUER}:8443"),
    *((entry, origin) for entry in ENTRIES for origin in ELSEWHERE),
]


def _listed(entry: str) -> list[tuple[str, str, str]]:
    """``(host, method, path)`` of listed routes, on the host that serves each."""
    issuer = MAIN if entry == ONE_HOST else WWW
    return [
        (MAIN, "GET", "/api/v1/auth/config"),
        (MAIN, "GET", "/health"),
        (issuer, "GET", "/health"),
        (issuer, "GET", METADATA),
        (issuer, "POST", "/mcp"),
    ]


@pytest.mark.parametrize(("entry", "origin"), ALLOWED)
def test_an_origin_of_the_entry(served, monkeypatch, entry, origin) -> None:
    use_profiles(monkeypatch, ENTRIES[entry], THIRD)
    for host, method, path in _listed(entry):
        plain = served.send(host, method, path)
        assert _cors(plain) == {}, path

        answer = served.send(host, method, path, origin)
        assert (answer.status_code, answer.content) == (plain.status_code, plain.content), path
        assert answer.headers["access-control-allow-origin"] == origin, path
        assert "access-control-allow-credentials" not in answer.headers, path
        assert "Origin" in _names(answer, "vary"), path

        asked = served.preflight(host, path, origin, method, **CREDENTIALS)
        assert (asked.status_code, asked.text) == (200, "OK"), path
        assert asked.headers["access-control-allow-origin"] == origin, path
        assert "access-control-allow-credentials" not in asked.headers, path
        assert "Origin" in _names(asked, "vary"), path
    assert served.touched() == []


@pytest.mark.parametrize(("entry", "origin"), NOT_ALLOWED)
def test_any_other_origin(served, monkeypatch, entry, origin) -> None:
    use_profiles(monkeypatch, ENTRIES[entry], THIRD)
    for host, method, path in _listed(entry):
        plain = served.send(host, method, path)
        answer = served.send(host, method, path, origin)
        if path == "/mcp":  # refuses a foreign origin itself
            assert (plain.status_code, answer.status_code) == (401, 403)
        else:
            assert (answer.status_code, answer.content) == (plain.status_code, plain.content), path
        asked = served.preflight(host, path, origin, method, **CREDENTIALS)
        assert (asked.status_code, asked.text) == (400, "Disallowed CORS origin"), path
        for response in (answer, asked):
            assert "access-control-allow-origin" not in response.headers, path
            assert "access-control-allow-credentials" not in response.headers, path
            assert "Origin" in _names(response, "vary"), path
    assert served.touched() == []


def test_the_settings_are_followed_per_request(served, monkeypatch) -> None:
    def allowed(origin: str) -> bool:
        answers = (
            served.preflight(MAIN, "/health", origin, "GET"),
            served.send(MAIN, "GET", "/health", origin),
        )
        (found,) = {"access-control-allow-origin" in answer.headers for answer in answers}
        return found

    old, new = (BASE, ISSUER), (f"{BASE}:8443", f"{ISSUER}:9443")
    assert [allowed(origin) for origin in (*old, *new)] == [True, True, False, False]
    use_profiles(monkeypatch, PORTS)
    assert [allowed(origin) for origin in (*old, *new)] == [False, False, True, True]


# --- what is not listed -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "path"),
    [
        (MAIN, "/api/v1/workspaces"),
        (WWW, "/api/v1/workspaces"),
        (WWW, f"/mcp/w/{GRANT_ID}"),
        (WWW, "/no-such-path"),
        # Listed for the other host.
        (MAIN, "/mcp"),
        (WWW, "/api/v1/auth/login"),
    ],
)
def test_a_path_that_is_not_served_has_no_cors_header(served, host, path) -> None:
    unknown = served.send(host, "GET", "/no-such-path")
    assert (unknown.status_code, unknown.content) == (404, UNKNOWN)
    assert _cors(unknown) == {}
    for origin in (BASE, ISSUER):
        for answer in (
            served.preflight(host, path, origin, "POST", **CREDENTIALS),
            served.send(host, "GET", path, origin, **CREDENTIALS),
            served.send(host, "POST", path, origin, **CREDENTIALS),
        ):
            assert (answer.status_code, answer.content) == (404, UNKNOWN)
            assert dict(answer.headers) == dict(unknown.headers)
    assert served.touched() == []


# --- the methods --------------------------------------------------------------------------------


def _rows() -> dict[tuple[str, str], set[str]]:
    """``(host, path)`` -> the methods of the table, each path on every host that serves it."""
    hosts = {"browser": [MAIN], "issuer": [WWW], "either": [MAIN, WWW]}
    rows: dict[tuple[str, str], set[str]] = {}
    for (method, path), origin in {**PROFILE_ROUTES, **PROFILE_ROUTE_PATTERNS}.items():
        for host in hosts[origin]:
            rows.setdefault((host, with_ids(path)), set()).add(method)
    return rows


def test_the_methods_are_those_of_the_table(monkeypatch, served) -> None:
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    rows = _rows()
    assert len(rows) >= 27
    for (host, path), methods in rows.items():
        origin = f"https://{host}"
        for method in methods:
            answer = served.preflight(host, path, origin, method, **CREDENTIALS)
            assert (answer.status_code, answer.text) == (200, "OK"), (method, path)
            assert _names(answer, "access-control-allow-methods") == sorted(methods), path
        for method in ("PATCH", "PUT"):
            answer = served.preflight(host, path, origin, method)
            assert (answer.status_code, answer.text) == (400, "Disallowed CORS method"), path
    assert served.touched() == []


@pytest.mark.parametrize(
    ("host", "path", "methods"),
    [
        (WWW, "/mcp", "DELETE, GET, HEAD, POST"),
        (WWW, "/api/v1/oauth/token", "POST"),
        (MAIN, f"/api/v1/me/oauth/connections/{GRANT_ID}", "DELETE"),
    ],
)
def test_the_methods_of_a_path(served, host, path, methods) -> None:
    answer = served.preflight(host, path, BASE, methods.split(", ")[0])
    assert answer.headers["access-control-allow-methods"] == methods


# --- the headers --------------------------------------------------------------------------------


def test_the_request_headers(served) -> None:
    known = (
        "authorization, content-type, accept, mcp-protocol-version, mcp-session-id, "
        "mcp-method, mcp-name"
    )
    for host, path in ((WWW, "/mcp"), (WWW, "/api/v1/oauth/token"), (MAIN, "/api/v1/auth/login")):
        answer = served.preflight(host, path, BASE, "POST", known, **CREDENTIALS)
        assert (answer.status_code, answer.text) == (200, "OK"), path
        for name in ("x-other", "x-api-key", "cookie"):
            for asked in (name, f"{known}, {name}"):
                refused = served.preflight(host, path, BASE, "POST", asked, **CREDENTIALS)
                assert (refused.status_code, refused.text) == (400, "Disallowed CORS headers")
    assert served.touched() == []


def test_the_exposed_headers(served) -> None:
    answer = served.send(WWW, "POST", "/mcp", BASE)
    assert answer.status_code == 401
    assert "www-authenticate" in answer.headers
    assert answer.headers["access-control-allow-origin"] == BASE
    assert set(_names(answer, "access-control-expose-headers")) == {
        "Retry-After",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "WWW-Authenticate",
        "Mcp-Session-Id",
    }


def test_the_vary_of_a_document_is_kept(served) -> None:
    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-authorization-server",
    ):
        answer = served.send(WWW, "GET", path, BASE)
        assert answer.headers["access-control-allow-origin"] == BASE, path
        assert _names(answer, "vary") == ["Host", "Origin"], path
    redirect = served.send(WWW, "GET", METADATA, BASE)
    assert redirect.status_code == 301
    assert redirect.headers["access-control-allow-origin"] == BASE


def test_a_request_with_the_same_credentials_is_recorded(served) -> None:
    """The counterpart of the preflights above: ``touched`` sees the session store and the database."""
    with pytest.raises(AssertionError, match="no database session expected"):
        served.send(MAIN, "GET", "/api/v1/auth/me", BASE, **CREDENTIALS)
    assert served.touched()[0] == "session"
    assert len(served.touched()) > 1


# --- the middleware alone -----------------------------------------------------------------------


async def _inner(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"inner"})


@pytest.fixture
def alone(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The middleware with ``CORS_ORIGINS=*`` and no route list in front of it."""
    use_profiles(monkeypatch, SECOND)
    wrapped = ProfileCORSMiddleware(
        _inner,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return TestClient(wrapped, base_url=BASE)


def test_a_wildcard_has_no_effect_on_a_profile(alone) -> None:
    foreign = {"origin": "https://foreign.example.net"}
    answer = alone.get("/health", headers=foreign)
    assert answer.status_code == 200
    assert "access-control-allow-origin" not in answer.headers
    assert "access-control-allow-credentials" not in answer.headers
    asked = alone.options("/health", headers={**foreign, "access-control-request-method": "GET"})
    assert (asked.status_code, asked.text) == (400, "Disallowed CORS origin")
    default = alone.get("/health", headers={**foreign, "host": "memory.example.com"})
    assert default.headers["access-control-allow-origin"] == foreign["origin"]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_path_that_is_not_listed_allows_no_method(alone, method) -> None:
    headers = {"origin": BASE, "access-control-request-method": method}
    answer = alone.options("/api/v1/workspaces", headers=headers)
    assert (answer.status_code, answer.text) == (400, "Disallowed CORS method")
    assert answer.headers["access-control-allow-methods"] == ""
