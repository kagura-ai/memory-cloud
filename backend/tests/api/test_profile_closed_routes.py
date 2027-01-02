"""Every route that is not listed is an unknown path on an additional host profile (#3425).

A walk over the routes of the application, on every host of an enabled entry with two
origins and a further name: what ``auth.profile_routes`` does not list for the host
gets the answer of a path that does not exist, whatever credential is sent, and no
store is asked. On the default host the same walk never meets the gate.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount, WebSocketRoute

import api.main as api_main
from api.main import app
from api.routes import auth as auth_routes
from api.routes.profile_start import register_profile_start_routes
from auth import session as auth_session
from auth.profile_routes import PROFILE_ROUTE_PATTERNS, PROFILE_ROUTES
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from db.base import get_db
from tests.api._profile_connection_routes import serve_connection_routes
from tests.api.test_email_signup_pins import Log
from tests.api.test_host_profile_gate import (
    PROFILES,
    _settings,
    storage_spies,  # noqa: F401
)
from tests.api.test_session_mfa_gate import (
    BODIES,
    FORMS,
    GATED,
    RENEWAL_TTL,
    _quiet_db,
    _routes,
    _url,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import (
    LISTED,
    SECOND_GOOGLE,
    http_scope,
    recording_store,
    use_access,
    use_google_clients,
    use_profiles,
)
from tests.auth._mfa_policy import set_policy
from tests.auth.test_profile_routes import THREE_NAMES, with_ids

HOSTS = THREE_NAMES.hosts
MAIN, WWW, _ALIAS = HOSTS
DEFAULT = "app.example.com"
ENTRY = replace(THREE_NAMES, self_signup=True, self_start=True)
UNKNOWN = b'{"error":"HTTP-404","message":"Not Found","details":{}}'
TOKEN = "A" * 43

Key = tuple[str, str]
LISTED_ROWS = {**PROFILE_ROUTES, **PROFILE_ROUTE_PATTERNS}
ORIGINS = {"browser": {MAIN}, "issuer": {WWW}, "either": {MAIN, WWW}}
MCP = "/mcp{path:path}"
#: What the inventory leaves out.
BY_HAND = [
    ("HEAD", "/api/v1/workspaces"),
    ("OPTIONS", "/api/v1/workspaces"),
    ("HEAD", "/health"),
    ("GET", "/docs"),
    ("GET", "/redoc"),
    ("GET", "/openapi.json"),
    ("GET", "/docs/oauth2-redirect"),
]


def _bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


CREDENTIALS: dict[str, dict[str, str]] = {
    "none": {},
    "session": {"cookie": f"{SESSION_COOKIE_NAME}=<sid>"},
    "api-key": _bearer(f"kagura_{TOKEN}"),
    "oauth-token": _bearer(TOKEN),
    "share-key": _bearer(f"kagura_sk_{TOKEN}"),
    "resource-token": {"x-resource-api-key": f"kagura_resource_{TOKEN}"},
    "internal-service": {
        **_bearer("an-internal-service-token"),
        "x-management-actor": "operator",
    },
}


@pytest.fixture
def client(monkeypatch, stack) -> Iterator[TestClient]:  # noqa: F811
    """The application with the routes of a non-empty setting; the entry is enabled."""
    test_client, _sessions = stack
    serve_connection_routes(monkeypatch)
    with monkeypatch.context() as environment:
        settings = _settings(environment, PROFILES)
    assert register_profile_start_routes(app, settings) is True
    # The custom-domain guard would answer the hosts of this test itself.
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    use_profiles(monkeypatch, ENTRY)
    yield test_client


@pytest.fixture
def answering(monkeypatch, client) -> TestClient:
    """``client`` for requests that reach a route: what the routes open themselves is quiet."""
    no_client = MagicMock()
    no_client.query.return_value.filter_by.return_value.first.return_value = None
    monkeypatch.setattr("api.routes.oauth.get_sync_session", lambda: no_client)
    monkeypatch.setattr("db.base.get_db", _quiet_db)
    set_policy(monkeypatch, "off")
    use_access(monkeypatch, default="allow")
    return client


def _ask(client: TestClient, host: str, method: str, url: str, **kwargs: Any) -> Any:
    client.cookies.clear()
    headers = {"host": host, **kwargs.pop("headers", {})}
    return client.request(
        method, f"https://{host}{url}", headers=headers, follow_redirects=False, **kwargs
    )


def _walked() -> list[tuple[Key, str]]:
    """Every registered ``(method, template)`` with an address of it."""
    return [
        ((method, path), _url(method, path, route).replace("//", "/"))
        for method, path, route in _routes()
    ] + [(key, key[1]) for key in BY_HAND]


def _served_on(key: Key, host: str) -> bool:
    """Whether the table lists ``key`` for ``host``; the MCP route by its bare address."""
    method, path = key
    origin = LISTED_ROWS.get((method, "/mcp" if path == MCP else path))
    return origin is not None and host in ORIGINS[origin]


# --- closed -------------------------------------------------------------------------------------


@pytest.mark.timeout(300)
@pytest.mark.parametrize("kind", list(CREDENTIALS))
def test_what_is_not_listed_is_an_unknown_path(request, monkeypatch, client, kind) -> None:
    sessions, recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    monkeypatch.setattr(auth_routes, "_session_manager", sessions)
    monkeypatch.setattr(auth_session, "_active_session_manager", sessions)
    sid = sessions.create_session(GATED, amr="pwd", host_profile="second")
    recorder.commands.clear()
    # From here on every statement and every Redis command fails and is counted.
    touched = request.getfixturevalue("storage_spies")
    app.dependency_overrides.pop(get_db)  # nothing stands in for the database here
    access = use_access(monkeypatch, default="allow")
    usage: Any = api_main.RequestLoggingMiddleware.__init__.__globals__["log_usage"]
    headers = {name: value.replace("<sid>", sid) for name, value in CREDENTIALS[kind].items()}

    unknown = _ask(client, MAIN, "GET", "/no-such-path", headers=headers)
    assert (unknown.status_code, unknown.content) == (404, UNKNOWN)

    wrong: list[str] = []
    walked = _walked()
    for key, url in walked:
        for host in HOSTS:
            if _served_on(key, host):
                continue
            answer = _ask(client, host, key[0], url, headers=headers)
            expected = b"" if key[0] == "HEAD" else UNKNOWN
            if (answer.status_code, answer.content) != (404, expected):
                wrong.append(f"{key} on {host}: {answer.status_code} {answer.content[:120]!r}")
    assert wrong == [], "\n".join(wrong[:40])
    assert len(walked) >= 500
    assert touched == {"db": 0, "redis": 0}
    assert recorder.commands == []
    assert access.calls == []
    usage.assert_not_called()


def test_the_walk_sees_every_kind_of_route(client) -> None:
    """Neither a mounted application nor a websocket route would be in the inventory."""
    assert not [route for route in app.routes if isinstance(route, Mount | WebSocketRoute)]


@pytest.mark.parametrize("prepared", [True, False], ids=["with-the-store", "before-start-up"])
def test_the_store_of_the_sessions_does_not_matter(monkeypatch, client, prepared) -> None:
    if not prepared:
        monkeypatch.setattr(api_main, "_session_middleware_manager", None)
    answer = _ask(client, MAIN, "GET", "/api/v1/workspaces")
    assert (answer.status_code, answer.content) == (404, UNKNOWN)
    assert _ask(client, MAIN, "GET", "/health").status_code == 200


def test_the_answer_has_no_header_of_a_route(client) -> None:
    (origin, *_) = get_settings().cors_origins_list
    asked = {"origin": origin, "access-control-request-method": "GET"}
    cases = [
        ("GET", "/no-such-path"),
        ("GET", "/api/v1/workspaces"),
        ("OPTIONS", "/api/v1/workspaces"),
        ("GET", "/api/v1/auth/google/login"),
        # A trailing slash is a redirect on the default host.
        ("GET", "/api/v1/auth/me/"),
        ("POST", "/api/v1/auth/profile-start/preview/"),
        ("PUT", "/mcp"),
    ]
    for method, path in cases:
        answer = _ask(client, MAIN, method, path, headers=asked)
        assert (answer.status_code, answer.content) == (404, UNKNOWN), path
        names = set(answer.headers)
        assert not names & {"set-cookie", "location", "www-authenticate", "allow"}, path
        assert not [n for n in names if n.startswith(("access-control-", "x-ratelimit-"))], path


@pytest.mark.parametrize(
    "path",
    ["/api/v1/auth/login/", "/api/v1/auth/passkeys/authenticate/verify", "/api/v1/oauth/register"],
)
def test_a_body_is_not_parsed(client, path) -> None:
    answer = _ask(
        client, MAIN, "POST", path, content=b"{", headers={"content-type": "application/json"}
    )
    assert (answer.status_code, answer.content) == (404, UNKNOWN)


async def test_the_body_is_not_read(client) -> None:
    async def receive() -> Any:
        raise AssertionError("the body was read")

    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    scope = http_scope(MAIN.encode(), extra=[(b"content-length", b"2")])
    path = "/api/v1/workspaces"
    scope |= {"method": "POST", "path": path, "raw_path": path.encode(), "query_string": b""}
    scope |= {"root_path": "", "scheme": "https", "server": (MAIN, 443), "http_version": "1.1"}
    await app(scope, receive, send)
    assert sent[0]["status"] == 404
    assert b"".join(message.get("body", b"") for message in sent[1:]) == UNKNOWN


def test_one_line_is_logged(monkeypatch, client) -> None:
    log = Log()
    monkeypatch.setattr(api_main, "logger", log)
    _ask(client, WWW, "GET", f"/api/v1/invitations/{TOKEN}?x=1", headers=_bearer("a-credential"))
    assert log.calls == [
        (
            "info",
            "host_profile_route_closed",
            {
                "profile": "second",
                "method": "GET",
                "path": "/api/v1/invitations/{token}",
            },
        )
    ]


# --- listed -------------------------------------------------------------------------------------


def _listed_requests() -> list[tuple[str, str, str]]:
    return [(method, with_ids(path), origin) for (method, path), origin in LISTED_ROWS.items()]


def test_a_listed_route_answers_on_the_host_of_its_origin_only(monkeypatch, answering) -> None:
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    google = MagicMock(**{"get_authorization_url_web.return_value": "https://idp.example.org/"})
    monkeypatch.setattr(auth_routes, "_oauth2_manager", google)
    wrong: list[str] = []
    for method, path, origin in _listed_requests():
        extra = {"data": FORMS[method, path]} if (method, path) in FORMS else {}
        for host in HOSTS:
            answer = _ask(answering, host, method, path, **extra)
            closed = answer.status_code == 404 and answer.content in (UNKNOWN, b"")
            if closed == (host in ORIGINS[origin]) or answer.status_code >= 500:
                wrong.append(f"{method} {path} on {host}: {answer.status_code}")
    assert wrong == [], "\n".join(wrong)


def test_a_preflight_of_a_listed_path_goes_on(answering) -> None:
    origin = f"https://{MAIN}"
    asked = {"origin": origin, "access-control-request-method": "POST"}
    for path, host, other in (
        ("/api/v1/oauth/token", WWW, MAIN),
        ("/api/v1/auth/login", MAIN, WWW),
    ):
        answer = _ask(answering, host, "OPTIONS", path, headers=asked)
        assert answer.status_code == 200
        assert answer.headers["access-control-allow-origin"] == origin
        closed = _ask(answering, other, "OPTIONS", path, headers=asked)
        assert (closed.status_code, closed.content) == (404, UNKNOWN)


# --- the default host ---------------------------------------------------------------------------


@pytest.mark.timeout(300)
@pytest.mark.usefixtures("request_limits_reported")
def test_the_default_host_never_meets_the_gate(monkeypatch, answering) -> None:
    def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the gate answered on the default host")

    monkeypatch.setattr(api_main, "_unlisted_route", never, raising=False)
    walked = _walked()

    def statuses() -> list[int]:
        found = []
        for key, url in walked:
            extra: dict[str, Any] = {}
            if key in FORMS:
                extra["data"] = FORMS[key]
            elif key in BODIES:
                extra["json"] = BODIES[key]
            found.append(_ask(answering, DEFAULT, key[0], url, **extra).status_code)
        return found

    use_profiles(monkeypatch)
    before = statuses()
    for profiles in ((ENTRY,), (LISTED,)):
        use_profiles(monkeypatch, *profiles)
        after = statuses()
        differ = [
            (key, old, new)
            for (key, _), old, new in zip(walked, before, after, strict=True)
            if old != new
        ]
        assert differ == []


def test_the_document_and_the_middlewares_are_the_same(monkeypatch, client) -> None:
    with_entry = json.dumps(app.openapi())
    monkeypatch.setattr(app, "openapi_schema", None)
    use_profiles(monkeypatch)
    assert json.dumps(app.openapi()) == with_entry
    assert [middleware.cls.__name__ for middleware in app.user_middleware] == [
        "PublicMcpDomainHostGuard",
        "CorrelationMiddleware",
        "RequestLoggingMiddleware",
        "SessionMiddlewareWrapper",
        "ProfileCORSMiddleware",
        "RateLimitMiddleware",
    ]
