"""The gate of listed, not enabled hosts (#3355).

``HostProfileGate`` is driven directly with a spy inner app, then through
``api.main.app``: with ``HOST_PROFILES`` empty the gate is not in the
middleware stack at all; with a listed host it is the outermost middleware,
outside ``PublicMcpDomainHostGuard``, and a request for that host reaches no
other middleware, no route, no database and no Redis.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from api.middleware.correlation import CorrelationMiddleware
from api.middleware.host_profile_gate import HostProfileGate, register_host_profile_gate
from api.middleware.profile_cors import ProfileCORSMiddleware
from api.middleware.public_mcp_domain_host import PublicMcpDomainHostGuard
from api.middleware.rate_limit import RateLimitMiddleware
from api.middleware.request_logger import RequestLoggingMiddleware
from config.settings import Settings, get_settings
from mcp_server.public import transport as pt
from mcp_server.public.transport import NOT_PUBLISHED_BODY

APP_HOST = "app.example.com"
LISTED = "second.example.org"
ALSO_LISTED = "www.second.example.org"
OTHER = "other.example.net"
HOSTS = frozenset({LISTED, ALSO_LISTED})
NOT_PUBLISHED_BYTES = json.dumps(NOT_PUBLISHED_BODY).encode()
PROFILES = json.dumps(
    [
        {
            "id": "second",
            "hosts": [LISTED, ALSO_LISTED],
            "base_url": f"https://{LISTED}",
            "enabled": False,
        }
    ]
)

_SRC = Path(__file__).resolve().parents[2] / "src"
_GATE_SOURCE = _SRC / "api" / "middleware" / "host_profile_gate.py"
_MAIN_SOURCE = _SRC / "api" / "main.py"


class _Spy:
    """An ASGI app that records its scopes and answers 200 with a cookie."""

    def __init__(self) -> None:
        self.scopes: list[dict] = []

    async def __call__(self, scope, receive, send) -> None:
        self.scopes.append(scope)
        if scope["type"] == "http":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [[b"set-cookie", b"kagura_session=x"]],
                }
            )
            await send({"type": "http.response.body", "body": b"inner"})


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return self.messages[0]["status"]

    @property
    def headers(self) -> dict[bytes, bytes]:
        return {bytes(k).lower(): bytes(v) for k, v in self.messages[0].get("headers", [])}

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.messages[1:])


class _WatchedScope(dict):
    """A scope that remembers which keys were read."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.read: set[str] = set()

    def __getitem__(self, key: str) -> Any:
        self.read.add(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self.read.add(key)
        return super().get(key, default)


def _scope(
    path: str = "/health",
    host: bytes | None = LISTED.encode(),
    *,
    kind: str = "http",
    method: str = "GET",
    extra: list[tuple[bytes, bytes]] | None = None,
) -> dict:
    headers: list[tuple[bytes, bytes]] = []
    if host is not None:
        headers.append((b"host", host))
    headers.extend(extra or [])
    scope: dict[str, Any] = {
        "type": kind,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "root_path": "",
    }
    if kind == "http":
        scope["method"] = method
    return scope


async def _receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _run(scope: dict, hosts: frozenset[str] = HOSTS) -> tuple[_Spy, _Recorder]:
    inner = _Spy()
    send = _Recorder()
    await HostProfileGate(inner, hosts=hosts)(scope, _receive, send)
    return inner, send


_REFUSAL = [
    {
        "type": "http.response.start",
        "status": 404,
        "headers": [[b"content-type", b"application/json"], [b"cache-control", b"no-store"]],
    },
    {"type": "http.response.body", "body": NOT_PUBLISHED_BYTES},
]


def _assert_refused(send: _Recorder) -> None:
    assert send.messages == _REFUSAL


# ----------------------------------------------------------------------------
# A listed host: one answer on every path and method
# ----------------------------------------------------------------------------

_ID = "00000000-0000-4000-8000-000000000001"

ROUTE_INVENTORY = [
    "/health",
    "/readiness",
    "/",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
    "/mcp",
    "/mcp/",
    "/mcp/w/" + _ID,
    "/mcp/public/pmcp_" + "A" * 22,
    "/api/v1/auth/login",
    "/api/v1/auth/google/callback",
    "/api/v1/oauth/authorize",
    "/api/v1/oauth/token",
    "/api/v1/workspaces",
    "/api/v1/system/info",
    "/oidc/jwks",
    "/internal/billing/plan",
    "/docs",
    "/openapi.json",
    "/no-such-route",
    "//mcp",
]


@pytest.mark.parametrize("path", ROUTE_INVENTORY)
@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "OPTIONS", "DELETE"])
async def test_listed_host_gets_the_same_answer_on_every_path(path, method) -> None:
    extra = [
        (b"cookie", b"kagura_session=abc"),
        (b"authorization", b"Bearer placeholder"),
        (b"origin", f"https://{APP_HOST}".encode()),
        (b"access-control-request-method", b"POST"),
    ]
    inner, send = await _run(_scope(path, method=method, extra=extra))
    _assert_refused(send)
    assert inner.scopes == []


async def test_the_answer_carries_no_cookie_cors_or_redirect_header() -> None:
    _inner, send = await _run(_scope("/api/v1/auth/login"))
    assert set(send.headers) == {b"content-type", b"cache-control"}
    assert send.headers[b"cache-control"] == b"no-store"
    assert send.headers[b"content-type"] == b"application/json"


async def test_the_body_has_the_bytes_of_the_custom_domain_refusal() -> None:
    """A listed host cannot be told from a name nobody serves by the body."""
    _inner, gate_send = await _run(_scope("/health"))
    guard_send = _Recorder()
    await PublicMcpDomainHostGuard._refuse("http", guard_send, bad_request=False)
    transport_send = _Recorder()
    await pt._send_not_published(transport_send)
    assert gate_send.status == guard_send.status == transport_send.status == 404
    assert gate_send.body == guard_send.body == transport_send.body == NOT_PUBLISHED_BYTES


@pytest.mark.parametrize(
    "host",
    [
        LISTED.encode(),
        ALSO_LISTED.encode(),
        b"Second.Example.ORG",
        b"second.example.org.",
        b"second.example.org:443",
        b"SECOND.example.org.:8443",
    ],
)
async def test_every_spelling_of_a_listed_host_is_refused(host) -> None:
    inner, send = await _run(_scope("/mcp", host, method="POST"))
    _assert_refused(send)
    assert inner.scopes == []


# ----------------------------------------------------------------------------
# Any other host: the inner application, untouched
# ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        APP_HOST.encode(),
        OTHER.encode(),
        b"sub.second.example.org",
        b"xsecond.example.org",
        b"example.org",
        b"testserver",
        b"api-blue:8080",
        b"10.0.0.5:8080",
        b"[::1]:8080",
        b"",
        None,
    ],
)
@pytest.mark.parametrize("path", ["/mcp", "/health", "/api/v1/auth/login"])
async def test_other_hosts_pass_untouched(host, path) -> None:
    scope = _scope(path, host)
    snapshot = dict(scope)
    inner, send = await _run(scope)
    assert len(inner.scopes) == 1
    assert inner.scopes[0] is scope
    assert scope == snapshot
    assert send.status == 200
    assert send.body == b"inner"


async def test_no_listed_host_means_no_header_is_read() -> None:
    scope = _WatchedScope(_scope("/health", extra=[(b"host", b"twice.example.org")]))
    inner, send = await _run(scope, hosts=frozenset())
    assert inner.scopes == [scope]
    assert "headers" not in scope.read
    assert send.status == 200


# ----------------------------------------------------------------------------
# Header shape, forwarded headers, websocket, lifespan
# ----------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/mcp", "/health"])
@pytest.mark.parametrize(
    "hosts",
    [
        (APP_HOST.encode(), LISTED.encode()),
        (LISTED.encode(), APP_HOST.encode()),
        (APP_HOST.encode(), APP_HOST.encode()),
    ],
)
async def test_two_host_headers_are_a_bad_request(path, hosts) -> None:
    inner, send = await _run(_scope(path, hosts[0], extra=[(b"Host", hosts[1])]))
    assert send.status == 400
    assert json.loads(send.body) == {"error": "bad_request"}
    assert send.headers[b"cache-control"] == b"no-store"
    assert b"set-cookie" not in send.headers
    assert inner.scopes == []


async def test_forwarded_host_headers_change_nothing() -> None:
    forwarded = [
        (b"x-forwarded-host", LISTED.encode()),
        (b"forwarded", f"host={LISTED}".encode()),
        (b"x-original-host", LISTED.encode()),
    ]
    # Application Host, forwarded headers naming a listed host: the application.
    scope = _scope("/health", APP_HOST.encode(), extra=forwarded)
    inner, send = await _run(scope)
    assert inner.scopes == [scope]
    assert send.status == 200

    # Listed Host, forwarded headers naming the application: still refused.
    back = [
        (b"x-forwarded-host", APP_HOST.encode()),
        (b"forwarded", f"host={APP_HOST}".encode()),
    ]
    inner, send = await _run(_scope("/api/v1/auth/login", extra=back))
    _assert_refused(send)
    assert inner.scopes == []


async def test_only_the_type_and_the_headers_of_the_scope_are_read() -> None:
    scope = _WatchedScope(_scope("/api/v1/auth/login", method="POST"))
    _inner, send = await _run(scope)
    _assert_refused(send)
    assert scope.read == {"type", "headers"}


async def test_listed_websocket_is_closed_before_accept() -> None:
    inner, send = await _run(_scope("/ws", kind="websocket"))
    assert send.messages == [{"type": "websocket.close", "code": 1008}]
    assert inner.scopes == []


async def test_websocket_with_two_host_headers_is_closed() -> None:
    scope = _scope("/ws", APP_HOST.encode(), kind="websocket", extra=[(b"host", b"x.example.org")])
    inner, send = await _run(scope)
    assert send.messages == [{"type": "websocket.close", "code": 1008}]
    assert inner.scopes == []


async def test_other_websocket_and_lifespan_pass() -> None:
    scope = _scope("/ws", APP_HOST.encode(), kind="websocket")
    inner, _send = await _run(scope)
    assert inner.scopes == [scope]
    lifespan = {"type": "lifespan"}
    inner, _send = await _run(lifespan)
    assert inner.scopes == [lifespan]


# ----------------------------------------------------------------------------
# Structure: no logging, no settings read per request, no storage
# ----------------------------------------------------------------------------


def test_the_gate_module_logs_nothing_and_opens_no_storage() -> None:
    tree = ast.parse(_GATE_SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    header_names: set[bytes] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"info", "warning", "error", "debug", "exception"}, node.attr
        elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
            header_names.add(node.value)
    banned = ("utils.logger", "logging", "structlog", "db", "redis", "sqlalchemy", "models")
    for module in imported:
        assert not any(module == b or module.startswith(b + ".") for b in banned), module
    # The one request header read is Host; no forwarded header is named.
    assert header_names == {b"host", b"cache-control", b"no-store"}


# ----------------------------------------------------------------------------
# Registration
# ----------------------------------------------------------------------------


def _settings(monkeypatch, profiles: str) -> Settings:
    for key in ("FRONTEND_URL", "API_URL", "OIDC_ISSUER", "KMC_MCP_URL"):
        monkeypatch.delenv(key, raising=False)
    for key in (
        "MCP_PUBLIC_DOMAINS_ENABLED",
        "MCP_PUBLIC_DOMAINS_ROUTING_TARGET",
        "MCP_PUBLIC_DOMAINS_APP_HOSTS",
        "MCP_PUBLIC_DOMAINS_RESERVED_SUFFIXES",
        "MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOST_PROFILES", profiles)
    return Settings(_env_file=None)


@pytest.mark.parametrize("profiles", ["", "  ", "[]"])
def test_empty_setting_registers_nothing(monkeypatch, profiles) -> None:
    fresh = FastAPI()
    assert register_host_profile_gate(fresh, _settings(monkeypatch, profiles)) is False
    assert fresh.user_middleware == []


def test_listed_hosts_register_the_gate_with_them(monkeypatch) -> None:
    fresh = FastAPI()
    fresh.add_middleware(PublicMcpDomainHostGuard)
    assert register_host_profile_gate(fresh, _settings(monkeypatch, PROFILES)) is True
    assert [m.cls for m in fresh.user_middleware] == [HostProfileGate, PublicMcpDomainHostGuard]
    assert fresh.user_middleware[0].kwargs == {"hosts": HOSTS}


def test_the_running_app_has_no_gate_while_the_setting_is_empty() -> None:
    """The test process starts with ``HOST_PROFILES`` empty: an unchanged stack."""
    from api.main import app

    assert get_settings().host_profile_list == ()
    assert HostProfileGate not in [m.cls for m in app.user_middleware]
    assert app.user_middleware[0].cls is PublicMcpDomainHostGuard
    chain: list[type] = []
    node: Any = app.build_middleware_stack()
    while node is not None and len(chain) < 50:
        chain.append(type(node))
        node = getattr(node, "app", None)
    assert HostProfileGate not in chain


def test_main_registers_the_gate_after_every_other_middleware() -> None:
    """In ``api.main`` the gate's registration follows the last ``add_middleware``."""
    tree = ast.parse(_MAIN_SOURCE.read_text(encoding="utf-8"))
    added: list[tuple[int, str]] = []
    registered: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "add_middleware":
            first = node.args[0]
            added.append((node.lineno, getattr(first, "id", "")))
        elif isinstance(func, ast.Name) and func.id == "register_host_profile_gate":
            registered.append(node.lineno)
            assert [getattr(arg, "id", "") for arg in node.args] == ["app", "settings"]
    assert len(registered) == 1
    assert "HostProfileGate" not in [name for _line, name in added]
    last_line, last_name = max(added)
    assert last_name == "PublicMcpDomainHostGuard"
    assert registered[0] > last_line


@pytest.fixture
def gated_app(monkeypatch):
    """``api.main.app`` with the gate registered as a non-empty setting does it.

    The application object is shared by the test process: its middleware list
    is replaced by a copy for this test and restored afterwards.
    """
    from api.main import app

    monkeypatch.setattr(app, "user_middleware", list(app.user_middleware))
    monkeypatch.setattr(app, "middleware_stack", None)
    assert register_host_profile_gate(app, _settings(monkeypatch, PROFILES)) is True
    return app


def _wrapped_middleware() -> list[type]:
    from api.main import SessionMiddlewareWrapper

    return [
        ProfileCORSMiddleware,
        SessionMiddlewareWrapper,
        RateLimitMiddleware,
        RequestLoggingMiddleware,
        CorrelationMiddleware,
        PublicMcpDomainHostGuard,
    ]


def test_the_gate_is_the_outermost_user_middleware(gated_app) -> None:
    assert gated_app.user_middleware[0].cls is HostProfileGate
    assert gated_app.user_middleware[1].cls is PublicMcpDomainHostGuard
    chain: list[type] = []
    node: Any = gated_app.build_middleware_stack()
    while node is not None and len(chain) < 50:
        chain.append(type(node))
        node = getattr(node, "app", None)
    gate_at = chain.index(HostProfileGate)
    # Only the framework's own wrappers sit outside the gate.
    for outer in chain[:gate_at]:
        assert outer.__module__.split(".")[0] in ("starlette", "fastapi"), outer
    for later in _wrapped_middleware():
        assert chain.index(later) > gate_at, later


@pytest.fixture
def reached(monkeypatch) -> list[str]:
    """Record which of the application's middleware a request passes through."""
    names: list[str] = []
    for cls in _wrapped_middleware():
        original = cls.__call__

        async def spy(self, scope, receive, send, _original=original, _name=cls.__name__):
            if scope.get("type") == "http":
                names.append(_name)
            await _original(self, scope, receive, send)

        monkeypatch.setattr(cls, "__call__", spy)
    return names


@pytest.fixture
def storage_spies(monkeypatch) -> dict[str, int]:
    """Count (and fail) every database statement, connection and Redis command."""
    import redis
    import redis.asyncio as redis_asyncio
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
    from sqlalchemy.orm import Session

    calls = {"db": 0, "redis": 0}

    def _db(*_args: Any, **_kwargs: Any):
        calls["db"] += 1
        raise AssertionError("database touched")

    def _redis(*_args: Any, **_kwargs: Any):
        calls["redis"] += 1
        raise AssertionError("redis touched")

    for cls, names in (
        (AsyncSession, ("execute", "scalar", "scalars", "get", "connection")),
        (Session, ("execute", "scalar", "scalars", "get", "connection")),
        (AsyncEngine, ("connect", "begin")),
        (Engine, ("connect", "begin")),
    ):
        for name in names:
            monkeypatch.setattr(cls, name, _db)
    for cls in (redis.Redis, redis_asyncio.Redis):
        monkeypatch.setattr(cls, "execute_command", _redis)
    return calls


@pytest.mark.parametrize("domains_enabled", [False, True])
async def test_a_listed_host_reaches_nothing_in_the_application(
    monkeypatch, gated_app, reached, storage_spies, domains_enabled
) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "mcp_public_domains_enabled", domains_enabled)
    monkeypatch.setattr(s, "mcp_public_endpoints_enabled", domains_enabled)
    monkeypatch.setattr(s, "mcp_public_domains_routing_target", "routing.example.net")
    load_alias = AsyncMock(return_value=(None, False))
    monkeypatch.setattr(pt, "_load_alias", load_alias)

    transport = httpx.ASGITransport(app=gated_app)
    async with httpx.AsyncClient(transport=transport, base_url=f"https://{LISTED}") as c:
        answers = [
            await c.get("/health", headers={"Origin": f"https://{APP_HOST}"}),
            await c.get("/readiness"),
            await c.get("/.well-known/oauth-protected-resource"),
            await c.get("/.well-known/openid-configuration"),
            await c.get("/.well-known/oauth-authorization-server"),
            await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            await c.get("/mcp/"),
            await c.get("/api/v1/system/info"),
            await c.post("/api/v1/auth/login", json={"email": "a@example.com", "password": "x"}),
            await c.options(
                "/api/v1/workspaces",
                headers={
                    "Origin": f"https://{APP_HOST}",
                    "Access-Control-Request-Method": "POST",
                },
            ),
            await c.get("/api/v1/workspaces", cookies={"kagura_session": "abc"}),
            await c.get("/no-such-route"),
        ]
    for r in answers:
        assert r.status_code == 404, r.request.url
        assert r.content == NOT_PUBLISHED_BYTES
        assert r.headers["cache-control"] == "no-store"
        assert "set-cookie" not in r.headers
        assert "location" not in r.headers
        assert "www-authenticate" not in r.headers
        assert not any(name.startswith("access-control-") for name in r.headers)
    assert len({(r.status_code, r.content, tuple(sorted(r.headers.items()))) for r in answers}) == 1
    assert reached == []
    assert storage_spies == {"db": 0, "redis": 0}
    load_alias.assert_not_awaited()


async def test_the_application_host_is_served_through_the_gate(gated_app, reached) -> None:
    """The same spies see an application request: the proof above is not vacuous."""
    transport = httpx.ASGITransport(app=gated_app)
    async with httpx.AsyncClient(transport=transport, base_url=f"https://{APP_HOST}") as c:
        r = await c.get("/health")
    assert r.status_code == 200
    assert set(reached) == {cls.__name__ for cls in _wrapped_middleware()}


# ----------------------------------------------------------------------------
# Listed hosts are never claimable as a custom domain
# ----------------------------------------------------------------------------


def test_listed_hosts_are_reserved_and_not_application_hosts(monkeypatch) -> None:
    from mcp_server.public import domains

    s = get_settings()
    monkeypatch.setattr(s, "frontend_url", f"https://{APP_HOST}")
    monkeypatch.setattr(s, "mcp_public_domains_app_hosts", "")
    monkeypatch.setattr(s, "host_profiles", "")
    assert domains.claimable_hostname(LISTED) == LISTED
    assert domains.is_reserved(LISTED) is False
    before = domains.application_hosts()

    # The setting changed in place is seen by the next call (memo key).
    monkeypatch.setattr(s, "host_profiles", PROFILES)
    for name in (LISTED, ALSO_LISTED, "Second.Example.org.", f"deep.{LISTED}"):
        assert domains.claimable_hostname(name) is None, name
    assert domains.is_reserved(LISTED) is True
    assert domains.claimable_hostname(OTHER) == OTHER
    # Not an application host: the custom-domain guard would not pass it through.
    assert domains.application_hosts() == before
    assert domains.classify_request_host(LISTED) == "foreign"

    monkeypatch.setattr(s, "host_profiles", "")
    assert domains.claimable_hostname(LISTED) == LISTED
