"""The CORS answers of the default host, whatever ``HOST_PROFILES`` holds (#3426).

Two recordings. The first asks the application and compares with literal values. The
second takes the CORS middleware the application registers, with its arguments, and
compares every message it sends with the one of the library's middleware: the same
status, the same header list in the same order and the same body.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

import api.main as main
from config.settings import get_settings
from tests.auth._host_profiles import LISTED, SECOND, http_scope, use_profiles
from tests.mcp_server.test_mcp_host_profile_pins import INITIALIZE

HOST = "memory.example.com"
#: The list was read when the application was imported.
ALLOWED = get_settings().cors_origins_list[0]
REFUSED = ["https://foreign.example.net", "https://second.example.org", "null"]
EXPOSED = "Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset"
PROFILES = pytest.mark.parametrize(
    "profiles", [(), (LISTED,), (SECOND,)], ids=["none", "listed", "enabled"]
)


# --- through the application --------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", f"https://{HOST}")
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    # No lifespan: a client that is not entered starts none.
    return TestClient(main.app, base_url=f"http://{HOST}")


def _cors(response: Any) -> dict[str, str]:
    return {k: v for k, v in response.headers.items() if k.startswith("access-control-")}


def _vary(response: Any) -> list[str]:
    return [name.strip() for name in response.headers["vary"].split(",")]


@PROFILES
@pytest.mark.parametrize("path", ["/api/v1/auth/login", "/mcp", "/no-such-path"])
def test_a_preflight(monkeypatch, client, path, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    asked = {
        "access-control-request-method": "POST",
        "access-control-request-headers": "x-anything",
    }
    answer = client.options(path, headers={"origin": ALLOWED, **asked})
    assert (answer.status_code, answer.text) == (200, "OK")
    assert answer.headers["access-control-allow-origin"] == ALLOWED
    assert answer.headers["access-control-allow-credentials"] == "true"
    assert answer.headers["access-control-allow-headers"] == "x-anything"
    assert answer.headers["access-control-max-age"] == "600"
    for origin in REFUSED:
        refused = client.options(path, headers={"origin": origin, **asked})
        assert (refused.status_code, refused.text) == (400, "Disallowed CORS origin"), origin
        assert "access-control-allow-origin" not in refused.headers, origin


@PROFILES
def test_a_request(monkeypatch, client, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    answer = client.get("/health", headers={"origin": ALLOWED})
    assert answer.status_code == 200
    assert _cors(answer) == {
        "access-control-allow-origin": ALLOWED,
        "access-control-allow-credentials": "true",
        "access-control-expose-headers": EXPOSED,
    }
    assert "Origin" in _vary(answer)
    for origin in REFUSED:
        other = client.get("/health", headers={"origin": origin})
        assert other.status_code == 200
        assert "access-control-allow-origin" not in other.headers, origin
    plain = client.get("/health")
    assert plain.status_code == 200
    assert _cors(plain) == {}


@PROFILES
def test_the_challenge_of_the_mcp_endpoint(monkeypatch, client, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    answer = client.post("/mcp", json=INITIALIZE, headers={"origin": ALLOWED})
    assert answer.status_code == 401
    assert "www-authenticate" in answer.headers
    assert answer.headers["access-control-allow-origin"] == ALLOWED
    assert answer.headers["access-control-expose-headers"] == EXPOSED


# --- against the library ------------------------------------------------------------------------

ORIGINS = [ALLOWED, *REFUSED, None]
#: The method of a request and its headers, without ``Origin``.
REQUESTS: dict[str, tuple[str, list[tuple[bytes, bytes]]]] = {
    "get": ("GET", []),
    "post": ("POST", []),
    "preflight-get": ("OPTIONS", [(b"access-control-request-method", b"GET")]),
    "preflight-put": ("OPTIONS", [(b"access-control-request-method", b"PUT")]),
    "preflight-headers": (
        "OPTIONS",
        [
            (b"access-control-request-method", b"POST"),
            (b"access-control-request-headers", b"authorization, x-anything"),
        ],
    ),
    "preflight-private-network": (
        "OPTIONS",
        [
            (b"access-control-request-method", b"GET"),
            (b"access-control-request-private-network", b"true"),
        ],
    ),
    "options": ("OPTIONS", []),
}


class Inner:
    """A small application: the same answer to every request; what reached it is kept."""

    def __init__(self) -> None:
        self.scopes: list[Any] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.scopes.append(scope)
        headers = [(b"content-type", b"text/plain"), (b"vary", b"Host"), (b"x-inner", b"1")]
        await send({"type": "http.response.start", "status": 207, "headers": headers})
        await send({"type": "http.response.body", "body": b"inner"})


def _registered() -> Any:
    """The one CORS middleware of the application."""
    (entry,) = [item for item in main.app.user_middleware if issubclass(item.cls, CORSMiddleware)]
    return entry


async def _messages(cls: Any, kwargs: dict[str, Any], scope: dict[str, Any]) -> list[Any]:
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(
            {**message, "headers": list(message["headers"])} if "headers" in message else message
        )

    async def receive() -> Any:
        return {"type": "http.request", "body": b"", "more_body": False}

    await cls(Inner(), **kwargs)({**scope, "headers": list(scope["headers"])}, receive, send)
    return sent


async def _same(scope: dict[str, Any], **changed: Any) -> list[Any]:
    entry = _registered()
    kwargs = {**entry.kwargs, **changed}
    expected = await _messages(CORSMiddleware, kwargs, scope)
    assert await _messages(entry.cls, kwargs, scope) == expected
    assert len(expected) == 2
    return expected


def _scope(name: str, origin: str | None, *hosts: bytes) -> dict[str, Any]:
    method, headers = REQUESTS[name]
    sent = [] if origin is None else [(b"origin", origin.encode())]
    scope = http_scope(*(hosts or (HOST.encode(),)), extra=[*sent, *headers])
    return {**scope, "method": method, "path": "/mcp"}


@PROFILES
@pytest.mark.parametrize("name", list(REQUESTS))
@pytest.mark.parametrize("origin", ORIGINS)
async def test_every_message_is_the_one_of_the_library(monkeypatch, origin, name, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    start, _ = await _same(_scope(name, origin))
    answered = dict(start["headers"]).get(b"access-control-allow-origin")
    assert answered == (ALLOWED.encode() if origin == ALLOWED else None)


@pytest.mark.parametrize("name", list(REQUESTS))
@pytest.mark.parametrize("origin", ORIGINS)
async def test_two_host_headers_are_the_default_host(monkeypatch, origin, name) -> None:
    use_profiles(monkeypatch, SECOND)
    await _same(_scope(name, origin, HOST.encode(), b"second.example.org"))


@PROFILES
@pytest.mark.parametrize("name", list(REQUESTS))
@pytest.mark.parametrize("origin", ORIGINS)
async def test_every_origin_allowed(monkeypatch, origin, name, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    start, _ = await _same(_scope(name, origin), allow_origins=["*"])
    answered = dict(start["headers"]).get(b"access-control-allow-origin")
    assert answered == (None if origin is None else origin.encode())


@PROFILES
@pytest.mark.parametrize("kind", ["websocket", "lifespan"])
async def test_another_kind_of_scope_passes_untouched(monkeypatch, kind, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    entry, reached = _registered(), []

    async def inner(*received: Any) -> None:
        reached.append(received)

    async def receive() -> Any:
        raise AssertionError("nothing is received")

    async def send(_message: Any) -> None:
        raise AssertionError("nothing is sent")

    scope: dict[str, Any] = {"type": kind}
    if kind == "websocket":
        scope = {**http_scope(b"second.example.org"), "type": kind}
    await entry.cls(inner, **entry.kwargs)(scope, receive, send)
    ((seen, *channels),) = reached
    assert seen is scope
    assert channels == [receive, send]
