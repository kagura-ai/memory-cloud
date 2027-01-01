"""What the OAuth paths answer and run, recorded as literals (#3405).

``CASES`` holds one request per path of the OAuth routes, the REST Bearer check
and the MCP endpoint, sent through the whole application on PostgreSQL.
``EXPECTED`` holds what that request did: its answer, the shapes of the SQL
statements of both engines in order, the commands of the session store's Redis
client and those of the application's asyncio Redis client. ``STATES`` are the
two states a deployment can be in: ``HOST_PROFILES`` empty, and one entry that
is not enabled. Both record the same but for a path that carries a web session:
``EXPECTED_LISTED`` holds the second recording of such a path.

The literals are never edited to follow a change.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import fakeredis.aioredis
import httpx
import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from sqlalchemy import create_engine, delete, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import sessionmaker

import auth.session
import db.base
import db.redis
import mcp_server.transport as transport
import mcp_server.transport_stateless as transport_stateless
from api import main
from api.routes import oauth as oauth_routes
from auth import host_profile_access as access
from auth.consent_csrf import consent_csrf_token
from auth.mcp_resource import mcp_resource_identifier
from auth.oauth_token_storage import hash_oauth_token
from auth.session import SESSION_COOKIE_NAME
from config.database import to_sync_database_url
from config.settings import get_settings
from mcp_server.session import MCPSessionManager
from models.auth import AuditLog, OAuth2AuthorizationCode, OAuth2Client, OAuth2Token, User
from tests._request_limits import leave_out_request_limit_io
from tests.api.test_session_mfa_gate import RENEWAL_TTL, RecordingRedis
from tests.auth._host_profiles import LISTED
from tests.auth._mfa_policy import no_policy_db, set_policy
from tests.conftest import TEST_DATABASE_URL
from tests.integration._sign_in_pins import bind_get_db, commands, shapes, watching_store
from tests.mcp_server.test_mcp_host_profile_pins import era
from utils.datetime import utcnow

ORIGIN = "https://memory.example.test"
CALLBACK = "https://client.example.test/callback"
KEPT_CALLBACK = "https://oauth-redirect.googleusercontent.com/r/example-connected-app"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MEMORY_SCOPE = "memory:read memory:write"
#: A scope that names no ``memory:*`` scope.
OTHER_SCOPE = "openid offline_access"
VERIFIER = "a-code-verifier-of-the-pins-0123456789-0123456789"
CLIENT_SECRET = "a-client-secret-of-the-pins"
CLIENT_IP = "127.0.0.1"
#: Values that no row carries.
UNKNOWN_CLIENT = "client-without-a-row"
UNKNOWN_VALUE = "value-without-a-row"
UNKNOWN_USER_CODE = "ZZZZZZZZ"
#: A route that takes an OAuth Bearer token and, for an account without a
#: workspace, answers before it reads anything of its own.
REST_PATH = "/api/v1/workspace/usage/current"

#: The ``HOST_PROFILES`` entries of each state; every request is on the default host.
STATES: dict[str, tuple[Any, ...]] = {"empty": (), "listed": (LISTED,)}

_HEADERS = ("location", "cache-control", "www-authenticate")
#: Keys of a JSON answer whose value was issued for the request, and their names.
_ISSUED = {
    "access_token": "access",
    "refresh_token": "refresh",
    "device_code": "device_code",
}
_TIMES = ("exp", "iat", "expires_at")


@dataclass(frozen=True)
class Recorded:
    """What one request did.

    ``statements`` are the shapes of both engines in order, ``store`` the commands of
    the session store's client, ``redis`` those of the asyncio client and its pipelines.
    """

    status: int
    body: Any
    headers: dict[str, str]
    statements: list[str]
    store: list[tuple[str, str]]
    redis: list[tuple[str, str]]


class BothEngines:
    """Every SQL statement of the asyncio and the synchronous engine, in one list."""

    def __init__(self, async_engine: Any, sync_engine: Any) -> None:
        self._engines = (async_engine.sync_engine, sync_engine)
        self.statements: list[str] = []

    def _record(self, conn, cursor, statement, parameters, context, executemany) -> None:
        self.statements.append(" ".join(statement.split()))

    def __enter__(self) -> BothEngines:
        for engine in self._engines:
            event.listen(engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc: Any) -> None:
        for engine in self._engines:
            event.remove(engine, "before_cursor_execute", self._record)


class _AsyncPipeline:
    """A pipeline of the asyncio fake that records its commands."""

    def __init__(self, recording: AsyncRedisRecorder, pipe: Any) -> None:
        self._recording = recording
        self._pipe = pipe

    async def __aenter__(self) -> _AsyncPipeline:
        await self._pipe.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._pipe.__aexit__(*exc)

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._pipe, name)
        if not callable(real) or name in ("execute", "reset"):
            return real

        def _call(*args: Any, **kwargs: Any) -> Any:
            self._recording.commands.append((name, args[0] if args else ""))
            result = real(*args, **kwargs)
            return self if result is self._pipe else result

        return _call


class AsyncRedisRecorder:
    """An asyncio fake that records each command, the ones inside a pipeline included."""

    def __init__(self) -> None:
        self.fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        self.commands: list[tuple[str, Any]] = []

    def pipeline(self, *args: Any, **kwargs: Any) -> _AsyncPipeline:
        return _AsyncPipeline(self, self.fake.pipeline(*args, **kwargs))

    def __getattr__(self, name: str) -> Any:
        real = getattr(self.fake, name)
        if not callable(real):
            return real

        def _call(*args: Any, **kwargs: Any) -> Any:
            self.commands.append((name, args[0] if args else ""))
            return real(*args, **kwargs)

        return _call


class _Page(HTMLParser):
    """The text of a page and what its forms send; no style, script or drawing."""

    _SILENT = ("style", "script", "svg")
    _SENT = ("form", "input", "select", "option")
    _KEPT = ("method", "action", "type", "name", "value", "selected")

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self._silent = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SILENT:
            self._silent += 1
        elif tag in self._SENT:
            kept = " ".join(f"{name}={value}" for name, value in attrs if name in self._KEPT)
            self.lines.append(f"<{tag} {kept}>")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SILENT:
            self._silent -= 1

    def handle_data(self, data: str) -> None:
        line = " ".join(data.split())
        if line and not self._silent:
            self.lines.append(line)


def page_lines(html: str) -> list[str]:
    page = _Page()
    page.feed(html)
    page.close()
    return page.lines


@dataclass
class World:
    """One account with a web session, four clients, and the recorders of a request."""

    maker: async_sessionmaker[AsyncSession]
    sync_factory: Any
    engines: tuple[Any, Any]
    store: RecordingRedis
    redis: AsyncRedisRecorder
    user_id: str
    sid: str
    #: Client ids: a public client with PKCE, one that keeps its refresh token, one of
    #: the device flow, and one with a secret (introspection takes no public client).
    web: str
    kept: str
    device: str
    secret: str
    #: Random value -> its name in a recording.
    names: dict[str, str] = field(default_factory=dict)

    # --- requests ---------------------------------------------------------------------

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One request that is not recorded."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=main.app, client=(CLIENT_IP, 50000), raise_app_exceptions=False
            ),
            base_url=ORIGIN,
        ) as client:
            return await client.request(method, url, **kwargs)

    async def record(self, method: str, url: str, **kwargs: Any) -> Recorded:
        """One request and what it did."""
        self.store.commands.clear()
        self.redis.commands.clear()
        with BothEngines(*self.engines) as recorder:
            answer = await self.request(method, url, **kwargs)
        body = self._body(answer)
        headers = {
            name: self._named(self._location(answer.headers[name]))
            for name in _HEADERS
            if name in answer.headers
        }
        return Recorded(
            status=answer.status_code,
            body=body,
            headers=headers,
            statements=shapes(recorder.statements),
            store=commands(self.store, self.names),
            redis=commands(self.redis, self.names),
        )

    def _named(self, value: str) -> str:
        for real in sorted(self.names, key=len, reverse=True):
            value = value.replace(real, self.names[real])
        return value

    def _location(self, value: str) -> str:
        code = dict(parse_qsl(urlsplit(value).query)).get("code")
        if code:
            self.names[code] = f"<code:{len(code)}>"
        return value

    def _body(self, answer: httpx.Response) -> Any:
        if answer.headers.get("content-type", "").startswith("text/html"):
            return [self._named(line) for line in page_lines(answer.text)]
        if not answer.content:
            return ""
        body = answer.json()
        if isinstance(body, dict):
            for key, name in _ISSUED.items():
                if isinstance(body.get(key), str):
                    self.names[body[key]] = f"<{name}:{len(body[key])}>"
            if isinstance(body.get("user_code"), str):
                self.names[body["user_code"]] = "<user_code>"
            for key in _TIMES:
                if key in body:
                    body[key] = "<time>"
        return json.loads(self._named(json.dumps(body)))

    @property
    def cookie(self) -> dict[str, str]:
        return {"cookie": f"{SESSION_COOKIE_NAME}={self.sid}"}

    # --- what a case needs before its request -------------------------------------------

    def authorize_url(self, client_id: str, **params: str) -> str:
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "state": "client-state",
            "scope": MEMORY_SCOPE,
            "code_challenge": create_s256_code_challenge(VERIFIER),
            "code_challenge_method": "S256",
            **params,
        }
        return f"/api/v1/oauth/authorize?{urlencode(query)}"

    def consent_form(self) -> dict[str, Any]:
        return {
            "headers": self.cookie,
            "data": {"confirm": "yes", "csrf_token": consent_csrf_token(self.sid)},
        }

    async def code(self, **params: str) -> str:
        """An authorization code of ``web``, approved by the account."""
        answer = await self.request(
            "POST", self.authorize_url(self.web, **params), **self.consent_form()
        )
        return dict(parse_qsl(urlsplit(answer.headers["location"]).query))["code"]

    async def pending_device(self) -> dict[str, Any]:
        """A device authorization nobody decided yet; its counters start again afterwards."""
        answer = await self.request(
            "POST", "/api/v1/oauth/device/authorize", data={"client_id": self.device}
        )
        assert answer.status_code == 200, answer.text
        await self.redis.fake.flushall()
        grant = answer.json()
        self.names[grant["user_code"]] = "<user_code>"
        return grant

    async def approved_device(self) -> dict[str, Any]:
        grant = await self.pending_device()
        answer = await self.request(
            "POST",
            "/api/v1/oauth/device/confirm",
            headers=self.cookie,
            json={"user_code": grant["user_code"], "approve": True},
        )
        assert answer.status_code == 200, answer.text
        return grant

    async def token(self, client_id: str, scope: str = MEMORY_SCOPE) -> tuple[str, str]:
        """A stored live token of ``client_id``: its access and its refresh token."""
        issued = (secrets.token_urlsafe(32), secrets.token_urlsafe(32))
        async with self.maker() as session:
            session.add(
                OAuth2Token(
                    client_id=client_id,
                    user_id=self.user_id,
                    access_token=hash_oauth_token(issued[0]),
                    refresh_token=hash_oauth_token(issued[1]),
                    scope=scope,
                    issued_at=utcnow(),
                    expires_in=3600,
                )
            )
            await session.commit()
        return issued


def _client(client_id: str, **columns: Any) -> OAuth2Client:
    return OAuth2Client(
        **{
            "client_id": client_id,
            "client_name": "OAuth client",
            "client_secret_hash": "",
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": MEMORY_SCOPE,
            "token_endpoint_auth_method": "none",
            "provider": "custom",
            **columns,
        }
    )


@asynccontextmanager
async def oauth_world(async_engine: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """The application over recorded engines and recorded Redis clients, and its rows."""
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    sync_engine = create_engine(to_sync_database_url(TEST_DATABASE_URL))
    # The driver's own first-connection reads happen here, not inside a recording.
    with sync_engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    sync_factory = sessionmaker(sync_engine, expire_on_commit=False)
    tag = uuid4().hex[:12]
    user_id = f"oauth-pin-{tag}"
    ids = {role: f"{role}-{tag}" for role in ("web", "kept", "device", "secret")}

    async with maker() as session:
        storage = await session.execute(
            text(
                "INSERT INTO oauth_token_storage (id, mode) VALUES (1, 'hashed') "
                "ON CONFLICT (id) DO NOTHING RETURNING id"
            )
        )
        created_storage = storage.first() is not None
        session.add(User(user_id=user_id, email=f"{user_id}@example.test", role="user"))
        session.add_all(
            [
                _client(ids["web"]),
                _client(
                    ids["kept"], provider="google_connected_apps", redirect_uris=[KEPT_CALLBACK]
                ),
                _client(
                    ids["device"],
                    redirect_uris=[],
                    grant_types=[DEVICE_GRANT, "refresh_token"],
                    response_types=[],
                ),
                _client(
                    ids["secret"],
                    client_secret_hash=hashlib.sha256(CLIENT_SECRET.encode()).hexdigest(),
                    token_endpoint_auth_method="client_secret_post",
                ),
            ]
        )
        await session.commit()

    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", ORIGIN)
    monkeypatch.setattr(settings, "google_connected_apps_redirect_uris", KEPT_CALLBACK)
    monkeypatch.setattr(settings, "oauth_surface_audience_clients", "")
    # The custom-domain guard would answer the host of these requests itself.
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)

    # The two engines: every ``get_db`` session, the access reader's own one
    # included, and the sync session of the OAuth routes.
    declared = db.base.get_db
    bind_get_db(monkeypatch, maker)
    monkeypatch.setitem(main.app.dependency_overrides, declared, db.base.get_db)

    @asynccontextmanager
    async def _own() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    monkeypatch.setattr(access, "_access_db", _own)
    monkeypatch.setattr(oauth_routes, "get_sync_session", sync_factory)

    # The two Redis clients.
    redis = AsyncRedisRecorder()
    real = db.redis.get_redis_client
    for module in list(sys.modules.values()):
        if getattr(module, "__dict__", {}).get("get_redis_client") is real:
            monkeypatch.setattr(module, "get_redis_client", lambda: redis)
    manager, store = watching_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(main, "_session_middleware_manager", manager)
    monkeypatch.setattr(auth.session, "_active_session_manager", manager)
    sid = manager.create_session(
        {
            "sub": user_id,
            "user_id": user_id,
            "email": f"{user_id}@example.test",
            "name": "A",
            "role": "user",
        },
        amr="pwd",
    )

    # What a request runs beside its route: the count of the request limits.
    leave_out_request_limit_io(monkeypatch)
    # What leaves the request.
    monkeypatch.setattr(oauth_routes, "schedule_security_notification", MagicMock())
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())

    # What the MCP endpoint does after it admitted a request is not the subject.
    sessions = MCPSessionManager()
    monkeypatch.setattr(transport, "get_session_manager", lambda: sessions)

    async def answered(send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def handle_post(_scope, _receive, send, _session, _headers) -> None:
        await answered(send)

    async def handle_stateless(send, _body, _headers, **_kwargs) -> None:
        await answered(send)

    monkeypatch.setattr(transport, "handle_streamable_http_post", handle_post)
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", handle_stateless)

    names = {
        user_id: "<user>",
        sid: "<sid>",
        consent_csrf_token(sid): "<csrf>",
        CLIENT_IP: "<ip>",
        **{client_id: f"<{role}>" for role, client_id in ids.items()},
    }
    try:
        yield World(
            maker=maker,
            sync_factory=sync_factory,
            engines=(async_engine, sync_engine),
            store=store,
            redis=redis,
            user_id=user_id,
            sid=sid,
            names=names,
            **ids,
        )
    finally:
        async with maker() as session:
            for statement in (
                delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.user_id == user_id),
                # The device codes and the tokens of a client go with it.
                delete(OAuth2Client).where(OAuth2Client.client_id.in_(ids.values())),
                delete(AuditLog).where(AuditLog.user_id == user_id),
                delete(User).where(User.user_id == user_id),
            ):
                await session.execute(statement)
            if created_storage:
                await session.execute(text("DELETE FROM oauth_token_storage WHERE id = 1"))
            await session.commit()
        sync_engine.dispose()


# --- the cases ------------------------------------------------------------------------------

Case = Callable[[World], Awaitable[Recorded]]
CASES: dict[str, Case] = {}


def _case(case: Case) -> Case:
    CASES[case.__name__] = case
    return case


@_case
async def authorize_page(world: World) -> Recorded:
    return await world.record("GET", world.authorize_url(world.web), headers=world.cookie)


@_case
async def authorize_page_unknown_client(world: World) -> Recorded:
    return await world.record("GET", world.authorize_url(UNKNOWN_CLIENT), headers=world.cookie)


@_case
async def consent(world: World) -> Recorded:
    return await world.record("POST", world.authorize_url(world.web), **world.consent_form())


@_case
async def consent_unknown_client(world: World) -> Recorded:
    return await world.record("POST", world.authorize_url(UNKNOWN_CLIENT), **world.consent_form())


async def _token(world: World, **form: str) -> Recorded:
    return await world.record("POST", "/api/v1/oauth/token", data=form)


async def _exchange(world: World, client_id: str, code: str) -> Recorded:
    return await _token(
        world,
        grant_type="authorization_code",
        client_id=client_id,
        code=code,
        redirect_uri=CALLBACK,
        code_verifier=VERIFIER,
    )


@_case
async def code_exchange(world: World) -> Recorded:
    return await _exchange(world, world.web, await world.code())


@_case
async def code_exchange_resource(world: World) -> Recorded:
    code = await world.code(resource=mcp_resource_identifier())
    return await _exchange(world, world.web, code)


@_case
async def code_exchange_unknown_code(world: World) -> Recorded:
    return await _exchange(world, world.web, UNKNOWN_VALUE)


@_case
async def code_exchange_unknown_client(world: World) -> Recorded:
    return await _exchange(world, UNKNOWN_CLIENT, await world.code())


async def _refresh(world: World, client_id: str, refresh_token: str) -> Recorded:
    return await _token(
        world, grant_type="refresh_token", client_id=client_id, refresh_token=refresh_token
    )


@_case
async def refresh_rotating(world: World) -> Recorded:
    return await _refresh(world, world.web, (await world.token(world.web))[1])


@_case
async def refresh_kept(world: World) -> Recorded:
    return await _refresh(world, world.kept, (await world.token(world.kept))[1])


@_case
async def refresh_unknown_token(world: World) -> Recorded:
    return await _refresh(world, world.web, UNKNOWN_VALUE)


async def _device_authorize(world: World, client_id: str) -> Recorded:
    return await world.record(
        "POST", "/api/v1/oauth/device/authorize", data={"client_id": client_id}
    )


@_case
async def device_authorize(world: World) -> Recorded:
    return await _device_authorize(world, world.device)


@_case
async def device_authorize_unknown_client(world: World) -> Recorded:
    return await _device_authorize(world, UNKNOWN_CLIENT)


async def _device_verify(world: World, user_code: str) -> Recorded:
    return await world.record("POST", "/api/v1/oauth/device/verify", json={"user_code": user_code})


@_case
async def device_verify(world: World) -> Recorded:
    return await _device_verify(world, (await world.pending_device())["user_code"])


@_case
async def device_verify_unknown_code(world: World) -> Recorded:
    return await _device_verify(world, UNKNOWN_USER_CODE)


async def _device_confirm(world: World, user_code: str, approve: bool) -> Recorded:
    return await world.record(
        "POST",
        "/api/v1/oauth/device/confirm",
        headers=world.cookie,
        json={"user_code": user_code, "approve": approve},
    )


@_case
async def device_confirm_approve(world: World) -> Recorded:
    return await _device_confirm(world, (await world.pending_device())["user_code"], True)


@_case
async def device_confirm_deny(world: World) -> Recorded:
    return await _device_confirm(world, (await world.pending_device())["user_code"], False)


@_case
async def device_confirm_unknown_code(world: World) -> Recorded:
    return await _device_confirm(world, UNKNOWN_USER_CODE, True)


async def _poll(world: World, device_code: str) -> Recorded:
    return await _token(
        world, grant_type=DEVICE_GRANT, client_id=world.device, device_code=device_code
    )


@_case
async def device_poll_pending(world: World) -> Recorded:
    return await _poll(world, (await world.pending_device())["device_code"])


@_case
async def device_poll_approved(world: World) -> Recorded:
    return await _poll(world, (await world.approved_device())["device_code"])


@_case
async def device_poll_unknown_code(world: World) -> Recorded:
    return await _poll(world, UNKNOWN_VALUE)


async def _revoke(world: World, client_id: str, token: str) -> Recorded:
    return await world.record(
        "POST", "/api/v1/oauth/revoke", data={"client_id": client_id, "token": token}
    )


@_case
async def revoke_access(world: World) -> Recorded:
    return await _revoke(world, world.web, (await world.token(world.web))[0])


@_case
async def revoke_refresh(world: World) -> Recorded:
    return await _revoke(world, world.web, (await world.token(world.web))[1])


@_case
async def revoke_unknown_token(world: World) -> Recorded:
    return await _revoke(world, world.web, UNKNOWN_VALUE)


@_case
async def revoke_unknown_client(world: World) -> Recorded:
    return await _revoke(world, UNKNOWN_CLIENT, (await world.token(world.web))[0])


async def _introspect(world: World, client_id: str, token: str) -> Recorded:
    form = {"client_id": client_id, "client_secret": CLIENT_SECRET, "token": token}
    return await world.record("POST", "/api/v1/oauth/introspect", data=form)


@_case
async def introspect_active(world: World) -> Recorded:
    return await _introspect(world, world.secret, (await world.token(world.secret))[0])


@_case
async def introspect_unknown_token(world: World) -> Recorded:
    return await _introspect(world, world.secret, UNKNOWN_VALUE)


@_case
async def introspect_unknown_client(world: World) -> Recorded:
    return await _introspect(world, UNKNOWN_CLIENT, (await world.token(world.secret))[0])


def _bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


async def _rest(world: World, token: str) -> Recorded:
    return await world.record("GET", REST_PATH, headers=_bearer(token))


@_case
async def rest_bearer_memory_scope(world: World) -> Recorded:
    return await _rest(world, (await world.token(world.web))[0])


@_case
async def rest_bearer_no_memory_scope(world: World) -> Recorded:
    return await _rest(world, (await world.token(world.web, OTHER_SCOPE))[0])


@_case
async def rest_bearer_unknown(world: World) -> Recorded:
    return await _rest(world, UNKNOWN_VALUE)


async def _mcp(world: World, token: str) -> Recorded:
    body, _headers = era("session")
    return await world.record("POST", "/mcp", json=body, headers=_bearer(token))


@_case
async def mcp_bearer_memory_scope(world: World) -> Recorded:
    return await _mcp(world, (await world.token(world.web))[0])


@_case
async def mcp_bearer_no_memory_scope(world: World) -> Recorded:
    return await _mcp(world, (await world.token(world.web, OTHER_SCOPE))[0])


@_case
async def mcp_bearer_unknown(world: World) -> Recorded:
    return await _mcp(world, UNKNOWN_VALUE)


# --- what they did ----------------------------------------------------------------------------

#: A read of the web session: the plain one, and the one that renews it.
SESSION_READ = ("get", "session:<sid>")
RENEWING_READ = [
    SESSION_READ,
    *[
        ("expire", "session:<sid>"),
        ("sadd", "user_sessions:<user>"),
        ("expire", "user_sessions:<user>"),
    ],
]

EXPECTED: dict[str, Recorded] = {
    "authorize_page": Recorded(
        status=200,
        body=[
            "Kagura Memory Cloud - Authorization",
            "Secure Authorization",
            "Authorization Request",
            "Allow this app to access your Kagura Memory Cloud",
            "OAuth client",
            "Read your memories",
            "Write new memories",
            "After you approve, you will be sent to",
            "client.example.test",
            "Signing in as",
            "<user>@example.test",
            "<form method=POST action=/api/v1/oauth/authorize?client_id=<web>&redirect_uri=https%3A%2F%2Fclient.example.test%2Fcallback&response_type=code&scope=memory%3Aread+memory%3Awrite&state=client-state&code_challenge=93LltLTApSQW4QkXWxfgakFBjwDLlkDjPm3wyRda9aM&code_challenge_method=S256>",
            "<input type=hidden name=confirm value=no>",
            "<input type=hidden name=csrf_token value=<csrf>>",
            "Cancel",
            "<form method=POST action=/api/v1/oauth/authorize?client_id=<web>&redirect_uri=https%3A%2F%2Fclient.example.test%2Fcallback&response_type=code&scope=memory%3Aread+memory%3Awrite&state=client-state&code_challenge=93LltLTApSQW4QkXWxfgakFBjwDLlkDjPm3wyRda9aM&code_challenge_method=S256>",
            "<input type=hidden name=confirm value=yes>",
            "<input type=hidden name=csrf_token value=<csrf>>",
            "Authorize",
        ],
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT users",
            "SELECT workspaces",
            "SELECT oauth_grant_settings",
        ],
        store=RENEWING_READ,
        redis=[],
    ),
    "authorize_page_unknown_client": Recorded(
        status=404,
        body={"error": "HTTP-404", "message": "Client not found", "details": {}},
        headers={},
        statements=["SELECT oauth_clients"],
        store=RENEWING_READ,
        redis=[],
    ),
    "consent": Recorded(
        status=303,
        body="",
        headers={
            "location": "https://client.example.test/callback?code=<code:48>&state=client-state"
        },
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT oauth_authorization_codes",
            "SELECT oauth_device_codes",
            "SELECT oauth_clients",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "INSERT oauth_authorization_codes",
        ],
        store=[*RENEWING_READ, SESSION_READ],
        redis=[],
    ),
    "consent_unknown_client": Recorded(
        status=400,
        body=[
            "Kagura Memory Cloud - Authorization Error",
            "Request Blocked",
            "This authorization request was blocked",
            "Kagura Memory Cloud could not authorize this request. The redirect_uri is missing, malformed, or not registered with the OAuth client. To protect you from phishing, the consent screen was not shown.",
            "If you are the OAuth client administrator, register this redirect_uri in the Kagura Memory Cloud admin panel and try again. If you arrived here from another app, ask its developer to update the redirect_uri it sends to Kagura.",
            "Attempted redirect_uri",
            "https://client.example.test/callback",
        ],
        headers={"cache-control": "no-store"},
        statements=["SELECT oauth_clients", "SELECT users"],
        store=RENEWING_READ,
        redis=[],
    ),
    "code_exchange": Recorded(
        status=200,
        body={
            "token_type": "Bearer",
            "access_token": "<access:43>",
            "expires_in": 3600,
            "scope": "memory:read memory:write",
            "refresh_token": "<refresh:43>",
        },
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_authorization_codes FOR UPDATE",
            "DELETE oauth_authorization_codes",
            "LOCK",
            "SELECT oauth_token_storage",
            "INSERT oauth_tokens",
            "SAVEPOINT",
            "INSERT audit_logs",
            "RELEASE SAVEPOINT",
        ],
        store=[],
        redis=[],
    ),
    "code_exchange_resource": Recorded(
        status=200,
        body={
            "token_type": "Bearer",
            "access_token": "<access:43>",
            "expires_in": 3600,
            "scope": "memory:read memory:write",
            "refresh_token": "<refresh:43>",
        },
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_authorization_codes FOR UPDATE",
            "DELETE oauth_authorization_codes",
            "LOCK",
            "SELECT oauth_token_storage",
            "INSERT oauth_tokens",
            "SAVEPOINT",
            "INSERT audit_logs",
            "RELEASE SAVEPOINT",
        ],
        store=[],
        redis=[],
    ),
    "code_exchange_unknown_code": Recorded(
        status=400,
        body={"error": "invalid_grant", "error_description": "Invalid 'code' in request."},
        headers={"cache-control": "no-store"},
        statements=["SELECT oauth_clients", "SELECT oauth_authorization_codes FOR UPDATE"],
        store=[],
        redis=[],
    ),
    "code_exchange_unknown_client": Recorded(
        status=400,
        body={
            "error": "invalid_client",
            "error_description": "The client does not exist on this server.",
        },
        headers={"cache-control": "no-store"},
        statements=["SELECT oauth_clients"],
        store=[],
        redis=[],
    ),
    "refresh_rotating": Recorded(
        status=200,
        body={
            "token_type": "Bearer",
            "access_token": "<access:43>",
            "expires_in": 3600,
            "scope": "memory:read memory:write",
            "refresh_token": "<refresh:43>",
        },
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT users FOR KEY SHARE",
            "SELECT oauth_tokens FOR UPDATE",
            "UPDATE oauth_tokens",
            "LOCK",
            "SELECT oauth_token_storage",
            "INSERT oauth_tokens",
            "SAVEPOINT",
            "INSERT audit_logs",
            "RELEASE SAVEPOINT",
        ],
        store=[],
        redis=[],
    ),
    "refresh_kept": Recorded(
        status=200,
        body={
            "token_type": "Bearer",
            "access_token": "<access:43>",
            "expires_in": 3600,
            "scope": "memory:read memory:write",
            "refresh_token": "<refresh:43>",
        },
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT users FOR KEY SHARE",
            "SELECT oauth_tokens FOR UPDATE",
            "LOCK",
            "SELECT oauth_token_storage",
            "UPDATE oauth_tokens",
            "SAVEPOINT",
            "INSERT audit_logs",
            "RELEASE SAVEPOINT",
        ],
        store=[],
        redis=[],
    ),
    "refresh_unknown_token": Recorded(
        status=400,
        body={"error": "invalid_grant"},
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT oauth_tokens FOR UPDATE",
        ],
        store=[],
        redis=[],
    ),
    "device_authorize": Recorded(
        status=200,
        body={
            "device_code": "<device_code:43>",
            "user_code": "<user_code>",
            "verification_uri": "https://memory.example.test/device",
            "verification_uri_complete": "https://memory.example.test/device?user_code=<user_code>",
            "expires_in": 600,
            "interval": 5,
        },
        headers={},
        statements=["SELECT oauth_clients", "INSERT oauth_device_codes"],
        store=[],
        redis=[
            ("incr", "device_authorize:<ip>"),
            ("ttl", "device_authorize:<ip>"),
            ("expire", "device_authorize:<ip>"),
        ],
    ),
    "device_authorize_unknown_client": Recorded(
        status=400,
        body={"error": "invalid_client", "error_description": "Unknown client_id"},
        headers={"cache-control": "no-store"},
        statements=["SELECT oauth_clients"],
        store=[],
        redis=[
            ("incr", "device_authorize:<ip>"),
            ("ttl", "device_authorize:<ip>"),
            ("expire", "device_authorize:<ip>"),
        ],
    ),
    "device_verify": Recorded(
        status=200,
        body={
            "user_code": "<user_code>",
            "client_name": "OAuth client",
            "scope": "memory:read memory:write",
            "expires_at": "<time>",
            "is_authorized": False,
            "is_expired": False,
        },
        headers={},
        statements=["SELECT oauth_device_codes", "SELECT oauth_clients"],
        store=[],
        redis=[
            ("incr", "device_verify:<ip>"),
            ("ttl", "device_verify:<ip>"),
            ("expire", "device_verify:<ip>"),
        ],
    ),
    "device_verify_unknown_code": Recorded(
        status=404,
        body={"error": "HTTP-404", "message": "Invalid user code", "details": {}},
        headers={},
        statements=["SELECT oauth_device_codes"],
        store=[],
        redis=[
            ("incr", "device_verify:<ip>"),
            ("ttl", "device_verify:<ip>"),
            ("expire", "device_verify:<ip>"),
        ],
    ),
    "device_confirm_approve": Recorded(
        status=200,
        body={"status": "approved", "user_code": "<user_code>"},
        headers={},
        statements=[
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "SELECT oauth_device_codes FOR UPDATE",
            "UPDATE oauth_device_codes",
        ],
        store=[*RENEWING_READ, SESSION_READ],
        redis=[],
    ),
    "device_confirm_deny": Recorded(
        status=200,
        body={"status": "denied", "user_code": "<user_code>"},
        headers={},
        statements=["SELECT oauth_device_codes FOR UPDATE", "UPDATE oauth_device_codes"],
        store=RENEWING_READ,
        redis=[],
    ),
    "device_confirm_unknown_code": Recorded(
        status=404,
        body={"error": "HTTP-404", "message": "Invalid user code", "details": {}},
        headers={},
        statements=[
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "SELECT oauth_device_codes FOR UPDATE",
        ],
        store=[*RENEWING_READ, SESSION_READ],
        redis=[],
    ),
    "device_poll_pending": Recorded(
        status=400,
        body={"error": "authorization_pending"},
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_device_codes FOR UPDATE",
            "SELECT oauth_device_codes",
            "UPDATE oauth_device_codes",
        ],
        store=[],
        redis=[],
    ),
    "device_poll_approved": Recorded(
        status=200,
        body={
            "token_type": "Bearer",
            "access_token": "<access:43>",
            "expires_in": 3600,
            "scope": "memory:read memory:write",
            "refresh_token": "<refresh:43>",
            "user_email": "<user>@example.test",
        },
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_device_codes FOR UPDATE",
            "SELECT oauth_device_codes",
            "SELECT users",
            "DELETE oauth_device_codes",
            "LOCK",
            "SELECT oauth_token_storage",
            "INSERT oauth_tokens",
            "SAVEPOINT",
            "INSERT audit_logs",
            "RELEASE SAVEPOINT",
        ],
        store=[],
        redis=[],
    ),
    "device_poll_unknown_code": Recorded(
        status=400,
        body={"error": "invalid_request", "error_description": "Invalid 'device_code' in payload"},
        headers={"cache-control": "no-store"},
        statements=["SELECT oauth_clients", "SELECT oauth_device_codes FOR UPDATE"],
        store=[],
        redis=[],
    ),
    "revoke_access": Recorded(
        status=200,
        body={"status": "ok"},
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens", "UPDATE oauth_tokens"],
        store=[],
        redis=[],
    ),
    "revoke_refresh": Recorded(
        status=200,
        body={"status": "ok"},
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens", "UPDATE oauth_tokens"],
        store=[],
        redis=[],
    ),
    "revoke_unknown_token": Recorded(
        status=200,
        body={"status": "ok"},
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
    "revoke_unknown_client": Recorded(
        status=401,
        body={"error": "invalid_client", "error_description": "Client authentication failed."},
        headers={
            "cache-control": "no-store",
            "www-authenticate": 'Basic realm="Kagura Memory Cloud OAuth"',
        },
        statements=["SELECT oauth_clients"],
        store=[],
        redis=[],
    ),
    "introspect_active": Recorded(
        status=200,
        body={
            "active": True,
            "client_id": "<secret>",
            "scope": "memory:read memory:write",
            "exp": "<time>",
            "iat": "<time>",
            "token_type": "Bearer",
        },
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
    "introspect_unknown_token": Recorded(
        status=200,
        body={"active": False},
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
    "introspect_unknown_client": Recorded(
        status=401,
        body={"error": "invalid_client", "error_description": "Client authentication failed."},
        headers={
            "cache-control": "no-store",
            "www-authenticate": 'Basic realm="Kagura Memory Cloud OAuth"',
        },
        statements=["SELECT oauth_clients"],
        store=[],
        redis=[],
    ),
    "rest_bearer_memory_scope": Recorded(
        status=400,
        body={
            "error": "HTTP-400",
            "message": "No workspace selected. Please select an workspace first.",
            "details": {},
        },
        headers={},
        statements=["SELECT oauth_tokens", "SELECT users"],
        store=[],
        redis=[],
    ),
    "rest_bearer_no_memory_scope": Recorded(
        status=403,
        body={
            "error": "HTTP-403",
            "message": "Insufficient scope: 'memory:read' required",
            "details": {},
        },
        headers={"www-authenticate": 'Bearer error="insufficient_scope", scope="memory:read"'},
        statements=["SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
    "rest_bearer_unknown": Recorded(
        status=401,
        body={"error": "HTTP-401", "message": "Invalid or expired Bearer token", "details": {}},
        headers={},
        statements=["SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
    "mcp_bearer_memory_scope": Recorded(
        status=200,
        body="",
        headers={},
        statements=["SELECT oauth_tokens", "SELECT oauth_grant_settings", "SELECT users"],
        store=[],
        redis=[],
    ),
    "mcp_bearer_no_memory_scope": Recorded(
        status=200,
        body="",
        headers={},
        statements=[
            "SELECT oauth_tokens",
            "SELECT oauth_clients",
            "SELECT oauth_grant_settings",
            "SELECT users",
        ],
        store=[],
        redis=[],
    ),
    "mcp_bearer_unknown": Recorded(
        status=401,
        body={"error": "invalid_token", "error_description": "Invalid or expired Bearer token"},
        headers={
            "www-authenticate": 'Bearer realm="Kagura Memory Cloud", error="invalid_token", error_description="Invalid or expired Bearer token", resource_metadata="https://memory.example.test/.well-known/oauth-protected-resource"'
        },
        statements=["SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
}

#: The paths of a web session with an entry listed. The access decision of the account is in
#: force then: the session is read once more, unrenewed, and its access rows are read, both
#: before anything else. The answer and every other statement and command are the same.
EXPECTED_LISTED: dict[str, Recorded] = {
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "authorize_page": replace(
        EXPECTED["authorize_page"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT oauth_clients",
            "SELECT users",
            "SELECT workspaces",
            "SELECT oauth_grant_settings",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "authorize_page_unknown_client": replace(
        EXPECTED["authorize_page_unknown_client"],
        statements=["SELECT account_host_profiles", "SELECT oauth_clients"],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "consent": replace(
        EXPECTED["consent"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT oauth_authorization_codes",
            "SELECT oauth_device_codes",
            "SELECT oauth_clients",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "INSERT oauth_authorization_codes",
        ],
        store=[SESSION_READ, *RENEWING_READ, SESSION_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "consent_unknown_client": replace(
        EXPECTED["consent_unknown_client"],
        statements=["SELECT account_host_profiles", "SELECT oauth_clients", "SELECT users"],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "device_confirm_approve": replace(
        EXPECTED["device_confirm_approve"],
        statements=[
            "SELECT account_host_profiles",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "SELECT oauth_device_codes FOR UPDATE",
            "UPDATE oauth_device_codes",
        ],
        store=[SESSION_READ, *RENEWING_READ, SESSION_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "device_confirm_deny": replace(
        EXPECTED["device_confirm_deny"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT oauth_device_codes FOR UPDATE",
            "UPDATE oauth_device_codes",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "device_confirm_unknown_code": replace(
        EXPECTED["device_confirm_unknown_code"],
        statements=[
            "SELECT account_host_profiles",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "SELECT oauth_device_codes FOR UPDATE",
        ],
        store=[SESSION_READ, *RENEWING_READ, SESSION_READ],
    ),
}


def expected(state: str, case: str) -> Recorded:
    """The literal of ``case`` in ``state``."""
    if state == "listed" and case in EXPECTED_LISTED:
        return EXPECTED_LISTED[case]
    return EXPECTED[case]
