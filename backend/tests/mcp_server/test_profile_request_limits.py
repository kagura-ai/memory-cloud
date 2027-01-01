"""The request limits of the MCP endpoint of an additional host profile (#3428).

``mcp_asgi_app`` is called directly, with the real authentication over a
stand-in for the token store, and a stand-in for the workspace lookup. The
counters are in memory and the clock of the limits stands still. The statements
and the Redis commands are in
``tests/integration/test_profile_mcp_request_limits_db.py``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from structlog.testing import capture_logs

import mcp_server.auth as mcp_auth
import mcp_server.transport as transport
import mcp_server.transport_stateless as transport_stateless
from auth.mcp_resource import profile_mcp_resource_identifier
from auth.session import SESSION_COOKIE_NAME
from config.plan_tiers import PlanName
from config.rate_limits import (
    PROFILE_MCP_REFUSED_CLIENT_WARNING,
    PROFILE_MCP_REFUSED_TOKEN_LIMIT,
    TIER_RATE_LIMITS,
    RateLimitConfig,
)
from config.settings import get_settings
from mcp_server.auth import OAuthGrant, bearer_token
from mcp_server.profile_connection import ProfileConnection, ProfileConnectionRefusal
from mcp_server.session import MCPSessionManager
from services import request_limits
from services.request_limits import RequestAllowance
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.mcp_server.test_mcp_host_profile_pins import (
    DEFAULT_HOST,
    ERAS,
    INITIALIZE,
    JSON_TYPE,
    Answer,
    bearer,
    era,
)
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request
from utils.exceptions import AuthenticationError, RedisError

pytestmark = pytest.mark.asyncio

SECOND_HOST = b"second.example.org"
THIRD_HOST = b"third.example.net"
ADDRESS = "203.0.113.7"
WORKSPACE = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
CONTEXT = UUID("7a1d9e40-52c6-4f0b-8f3e-6b5a4c3d2e1f")
NOON = datetime(2030, 1, 2, 12, 0, 30)
LIMIT = 3
PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}

LIVE = "opaque-live-token"
SAME_ACCOUNT = "opaque-token-of-another-client"
OTHER_ACCOUNT = "opaque-token-of-another-account"
ELSEWHERE = "opaque-token-for-another-resource"
BROKEN = "opaque-token-that-cannot-be-looked-up"
NO_ACCESS = "opaque-token-without-access"
NO_WORKSPACE = "opaque-token-without-workspace"
API_KEY = "kagura_a-key-of-the-account"
#: Token -> the account it belongs to.
ACCOUNTS = {
    LIVE: "user-1",
    SAME_ACCOUNT: "user-1",
    OTHER_ACCOUNT: "user-2",
    ELSEWHERE: "user-1",
    NO_ACCESS: "user-3",
    NO_WORKSPACE: "user-4",
}

TOO_MANY = (
    b'{"error": "rate_limit_exceeded", '
    b'"error_description": "Too many requests. Retry after 60 seconds."}'
)
HANDLE_POST = transport.handle_streamable_http_post
HANDLE_STATELESS = transport_stateless.handle_stateless_post


@dataclass
class Counters:
    """The three counter functions, in memory; ``down`` names those that fail."""

    values: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    down: dict[str, Exception] = field(default_factory=dict)

    def _called(self, name: str, key: str) -> None:
        self.calls.append((name, key))
        if name in self.down:
            raise self.down[name]

    async def increment(self, key: str, ttl: int | None = None) -> int:
        self._called("increment", key)
        assert ttl == 60
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def incrby(self, key: str, amount: int, ttl: int | None = None) -> int:
        self._called("incrby", key)
        assert ttl == 60
        self.values[key] = self.values.get(key, 0) + amount
        return self.values[key]

    async def read(self, key: str) -> int:
        self._called("read", key)
        return self.values.get(key, 0)

    def of(self, kind: str) -> dict[str, int]:
        return {key: value for key, value in self.values.items() if key.split(":")[3] == kind}


@dataclass
class Door:
    """The endpoint, its stand-ins and what a request did."""

    counters: Counters = field(default_factory=Counters)
    manager: MCPSessionManager = field(default_factory=MCPSessionManager)
    now: datetime = NOON
    allowance: RequestAllowance | None = field(default_factory=RequestAllowance)
    scope: str = "memory:read memory:write"
    lookups: list[str] = field(default_factory=list)
    audited: list[str] = field(default_factory=list)
    handled: int = 0
    reads: int = 0
    #: Runs when the body is read.
    on_read: Callable[[], None] | None = None
    logs: list[Any] = field(default_factory=list)
    sent: set[str] = field(default_factory=set)

    async def send(
        self,
        body: Any = None,
        token: str | None = LIVE,
        headers: dict[bytes, bytes] | None = None,
        *,
        method: str = "POST",
        host: bytes = SECOND_HOST,
        address: str | None = ADDRESS,
        credentials: list[tuple[bytes, bytes]] | None = None,
    ) -> Answer:
        raw = json.dumps(body).encode() if body is not None else b""
        messages: list[Any] = []

        async def receive() -> dict[str, Any]:
            self.reads += 1
            if self.on_read is not None:
                self.on_read()
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message: Any) -> None:
            messages.append(message)

        if credentials is None:
            credentials = list(bearer(token).items()) if token is not None else []
            if token is not None:
                self.sent.add(token)
        scope: dict[str, Any] = {
            "type": "http",
            "method": method,
            "path": "/mcp/",
            "query_string": b"",
            "headers": [(b"host", host), *(headers or {}).items(), *credentials],
        }
        if address is not None:
            scope["client"] = (address, 50000)
        await transport.mcp_asgi_app(scope, receive, send)
        return Answer(
            messages[0]["status"],
            [list(header) for header in messages[0]["headers"]],
            b"".join(message.get("body", b"") for message in messages[1:]),
        )

    async def first(self, era_name: str, token: str = LIVE, **sent: Any) -> Answer:
        body, headers = era(era_name)
        return await self.send(body, token, headers, **sent)

    async def statuses(self, number: int, token: str = LIVE, **sent: Any) -> list[int]:
        return [(await self.send(PING, token, **sent)).status for _ in range(number)]

    def events(self, name: str | None = None) -> list[dict[str, Any]]:
        """The lines of the limits, in order."""
        mine = (
            "rate_limit_exceeded",
            "request_limit_would_refuse",
            "quota_check_failed_open",
            "mcp_refused_requests_high",
            "mcp_profile_limit_failed",
        )
        return [line for line in self.logs if line["event"] in ((name,) if name else mine)]

    def next_minute(self) -> None:
        self.now += timedelta(minutes=1)


def stand_in_handlers(monkeypatch: pytest.MonkeyPatch, door: Door) -> None:
    async def answered(send: Any) -> None:
        door.handled += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def handle_post(_scope: Any, receive: Any, send: Any, *_: Any) -> None:
        await answered(send)

    async def handle_stateless(send: Any, *_args: Any, **_kwargs: Any) -> None:
        await answered(send)

    monkeypatch.setattr(transport, "handle_streamable_http_post", handle_post)
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", handle_stateless)


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[Door]:
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    use_profiles(monkeypatch, SECOND, THIRD)
    monkeypatch.setitem(TIER_RATE_LIMITS, PlanName.FREE, RateLimitConfig(LIMIT))
    monkeypatch.setattr(get_settings(), "request_limits_mode", "enforce")
    state = Door()
    for name in ("increment", "incrby", "read"):
        target = "read_counter" if name == "read" else f"{name}_counter"
        monkeypatch.setattr(request_limits, target, getattr(state.counters, name))
    monkeypatch.setattr("mcp_server.profile_limits.utcnow", lambda: state.now)

    async def verify(token: str, *, host_profile: str) -> OAuthGrant | None:
        state.lookups.append(token)
        if token == BROKEN:
            raise OSError("down")
        if token not in ACCOUNTS:
            return None
        resource = profile_mcp_resource_identifier(host_profile)
        return OAuthGrant(
            ACCOUNTS[token],
            state.scope,
            "https://other.example.test/mcp" if token == ELSEWHERE else resource,
            client_id="client-1",
            host_profile=host_profile,
        )

    async def no_key_lookup(_key: str) -> None:
        pytest.fail("an API key was looked up")

    async def resolve(user_id: str, *, host_profile: str) -> Any:
        if user_id == ACCOUNTS[NO_ACCESS]:
            return ProfileConnectionRefusal("no_access")
        if user_id == ACCOUNTS[NO_WORKSPACE]:
            return ProfileConnectionRefusal("no_workspace")
        return ProfileConnection(WORKSPACE, CONTEXT, state.allowance)

    async def audit(*_args: Any, credential: str, **_kwargs: Any) -> None:
        state.audited.append(credential)

    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)
    monkeypatch.setattr(mcp_auth, "_verify_api_key", no_key_lookup)
    monkeypatch.setattr("services.sign_in_records.record_rejected_credential", audit)
    monkeypatch.setattr(transport, "resolve_profile_connection", resolve)
    monkeypatch.setattr(transport, "get_session_manager", lambda: state.manager)
    stand_in_handlers(monkeypatch, state)
    with capture_logs() as logs:
        state.logs = logs
        yield state

    # After every test: nothing that was counted or logged names a credential or an address.
    written = [repr(logs), *(key for _name, key in state.counters.calls), caplog.text]
    for token in state.sent:
        digest = hashlib.sha256(token.encode()).hexdigest()
        for text in written:
            assert token not in text
            assert digest[:16] not in text
    assert not [text for text in written if "203.0.113." in text]


def _report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "request_limits_mode", "report")


# ---------------------------------------------------------- the limit of the minute


@ERAS
async def test_the_limit_of_a_minute(door: Door, era_name: str) -> None:
    for _ in range(LIMIT):
        answer = await door.first(era_name)
        assert answer.status == 200
        assert not [name for name, _ in answer.headers if b"ratelimit" in name]
    opened, read = len(door.manager._sessions), door.reads

    over = await door.first(era_name)
    headers = dict(over.headers)
    reset = int(headers.pop(b"x-ratelimit-reset"))
    assert reset > 0
    assert (over.status, over.body) == (429, TOO_MANY)
    assert headers == {
        JSON_TYPE[0]: JSON_TYPE[1],
        b"retry-after": b"60",
        b"x-ratelimit-limit": b"3",
        b"x-ratelimit-remaining": b"0",
    }
    # No handler ran, no session was opened and the body was not read.
    assert (door.handled, len(door.manager._sessions), door.reads) == (LIMIT, opened, read)
    assert door.counters.of("user") == {
        "rate_limit:mcp:second:user:user-1:minute:2030-01-02-12-00": LIMIT + 1
    }
    assert door.events() == [
        {
            "event": "rate_limit_exceeded",
            "log_level": "warning",
            "quota": "mcp_per_minute",
            "count": LIMIT + 1,
            "limit": LIMIT,
            "user_id": "user-1",
            "path": "/mcp/",
            "caller": "oauth_bearer",
            "plan": "free",
            "workspace_id": str(WORKSPACE),
            "profile": "second",
        }
    ]

    door.next_minute()
    assert (await door.first(era_name)).status == 200


@pytest.mark.parametrize("method", ["GET", "DELETE"])
async def test_every_method_counts(door: Door, method: str) -> None:
    opened = await door.send(INITIALIZE)
    assert opened.status == 200
    (session_id,) = door.manager._sessions
    named = {b"mcp-session-id": session_id.encode()}
    assert (await door.send(None, headers=named, method="GET")).status == 405
    assert (await door.send(None, headers=named, method="GET")).status == 405
    held = door.manager._sessions[session_id]
    active = held.last_active_at
    assert (await door.send(None, headers=named, method=method)).status == 429
    assert door.manager._sessions == {session_id: held}
    assert held.last_active_at == active
    door.next_minute()
    expected = 405 if method == "GET" else 204
    assert (await door.send(None, headers=named, method=method)).status == expected


async def test_who_shares_a_count(door: Door) -> None:
    assert await door.statuses(2) == [200, 200]
    # Another connection of the account, from another address.
    assert await door.statuses(2, SAME_ACCOUNT, address="203.0.113.8") == [200, 429]
    # Another account, and the same account on another profile.
    assert await door.statuses(LIMIT, OTHER_ACCOUNT) == [200] * LIMIT
    assert await door.statuses(LIMIT, host=THIRD_HOST) == [200] * LIMIT
    assert sorted(door.counters.of("user").items()) == [
        ("rate_limit:mcp:second:user:user-1:minute:2030-01-02-12-00", 4),
        ("rate_limit:mcp:second:user:user-2:minute:2030-01-02-12-00", 3),
        ("rate_limit:mcp:third:user:user-1:minute:2030-01-02-12-00", 3),
    ]


async def test_the_plan_of_the_moment_counts(door: Door) -> None:
    assert await door.statuses(LIMIT + 1) == [200] * LIMIT + [429]
    door.allowance = RequestAllowance(PlanName.BASIC, str(WORKSPACE))
    assert await door.statuses(1) == [200]
    door.allowance = RequestAllowance()
    assert await door.statuses(1) == [429]


async def test_a_plan_that_was_not_read_limits_nothing(door: Door) -> None:
    door.allowance = None
    assert await door.statuses(LIMIT + 2) == [200] * (LIMIT + 2)
    assert (await door.send([PING] * 50)).status == 200
    assert door.counters.values == {}
    assert door.events() == []


# ------------------------------------------------------------------------- batches


@pytest.mark.parametrize(("limit", "status"), [(51, 200), (50, 200), (49, 429)])
async def test_a_batch_counts_its_messages(
    door: Door, monkeypatch: pytest.MonkeyPatch, limit: int, status: int
) -> None:
    monkeypatch.setitem(TIER_RATE_LIMITS, PlanName.FREE, RateLimitConfig(limit))
    answer = await door.send([PING] * 50)
    assert answer.status == status
    ran = status == 200
    assert (door.handled, len(door.manager._sessions)) == ((1, 1) if ran else (0, 0))
    assert list(door.counters.of("user").values()) == [50]
    assert [line["count"] for line in door.events()] == ([] if ran else [50])
    if not ran:
        assert answer.body == TOO_MANY
        assert answer.header(b"x-ratelimit-limit") == b"49"


@pytest.mark.parametrize(
    "body", [[PING], [PING] * 51, [], PING, "text"], ids=["one", "too-many", "empty", "object", "s"]
)
async def test_a_body_that_adds_nothing(door: Door, body: Any) -> None:
    assert (await door.send(body)).status == 200
    assert list(door.counters.of("user").values()) == [1]
    assert [name for name, _key in door.counters.calls] == ["read", "increment"]


async def test_a_batch_that_is_read_in_the_next_minute(door: Door) -> None:
    door.on_read = door.next_minute
    assert (await door.send([PING] * 2)).status == 200
    assert door.counters.of("user") == {
        "rate_limit:mcp:second:user:user-1:minute:2030-01-02-12-00": 2
    }


# ------------------------------------------------------------------ refused tokens

REFUSED_TOKENS = pytest.mark.parametrize(
    ("token", "status", "error"),
    [
        ("opaque-unknown-token", 401, "invalid_token"),
        (ELSEWHERE, 401, "invalid_token"),
        (API_KEY, 401, "invalid_token"),
        (NO_ACCESS, 403, "access_denied"),
        (NO_WORKSPACE, 403, "workspace_not_available"),
    ],
    ids=["unknown", "other-resource", "api-key", "no-access", "no-workspace"],
)


@REFUSED_TOKENS
async def test_a_token_that_is_refused_again_and_again(
    door: Door, token: str, status: int, error: str
) -> None:
    for _ in range(PROFILE_MCP_REFUSED_TOKEN_LIMIT):
        answer = await door.send(PING, token)
        assert (answer.status, json.loads(answer.body)["error"]) == (status, error)
    asked = [] if token == API_KEY else [token] * PROFILE_MCP_REFUSED_TOKEN_LIMIT
    audited = list(door.audited)
    assert door.lookups == asked
    assert len(audited) == (30 if token in (API_KEY, "opaque-unknown-token") else 0)

    answer = await door.send(PING, token)
    # No limit headers, and no challenge: a new authorization does not help.
    assert answer == Answer(429, [JSON_TYPE, [b"retry-after", b"60"]], TOO_MANY)
    assert (door.lookups, door.audited, door.reads) == (asked, audited, 0)
    (line,) = door.events()
    client = line.pop("client")
    assert len(client) == 16
    assert line == {
        "event": "rate_limit_exceeded",
        "log_level": "warning",
        "quota": "mcp_refused_token",
        "count": PROFILE_MCP_REFUSED_TOKEN_LIMIT,
        "limit": PROFILE_MCP_REFUSED_TOKEN_LIMIT,
        "user_id": None,
        "path": "/mcp/",
        "caller": "oauth_bearer",
        "plan": None,
        "workspace_id": None,
        "profile": "second",
    }
    # Each refusal and the 429 count for the address; the account's minute is not touched.
    assert list(door.counters.of("client").values()) == [31]
    assert door.counters.of("user") == {}

    door.next_minute()
    assert (await door.send(PING, token)).status == status
    assert len(door.lookups) == (0 if token == API_KEY else 31)


async def test_only_the_same_token_from_the_same_address_is_held(door: Door) -> None:
    unknown = "opaque-unknown-token"
    assert await door.statuses(31, unknown) == [401] * 30 + [429]
    assert await door.statuses(1, "opaque-other-unknown-token") == [401]
    assert await door.statuses(1, unknown, address="203.0.113.8") == [401]
    assert await door.statuses(1, unknown, host=THIRD_HOST) == [401]
    assert await door.statuses(1) == [200]
    assert await door.statuses(1, unknown) == [429]


@pytest.mark.parametrize(
    "credentials",
    [
        [],
        [(b"cookie", f"{SESSION_COOKIE_NAME}=sid-1".encode())],
        [*bearer("opaque-one").items(), *bearer("opaque-two").items()],
        [*bearer(LIVE).items(), *bearer(LIVE).items()],
        [(b"authorization", b"Basic x")],
        [(b"authorization", b"Bearer")],
        [(b"authorization", b"Bearer a b")],
        [(b"authorization", b"Bearer \xff")],
        [(b"authorization", b"")],
    ],
    ids=["none", "cookie", "two", "twice", "basic", "empty", "spaces", "bytes", "blank"],
)
async def test_a_request_without_one_readable_token_is_never_counted(
    door: Door, credentials: list[tuple[bytes, bytes]]
) -> None:
    for _ in range(40):
        assert (await door.send(PING, credentials=credentials)).status == 401
    assert (door.counters.calls, door.lookups, door.events()) == ([], [], [])


async def test_a_refused_origin_is_not_counted(door: Door) -> None:
    headers = {b"origin": b"https://other.example.test"}
    for _ in range(40):
        assert (await door.send(PING, "opaque-unknown-token", headers)).status == 403
    assert door.counters.calls == []


async def test_a_token_without_the_scope_of_a_tool_is_no_refused_token(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", HANDLE_STATELESS)
    door.allowance = RequestAllowance(PlanName.BASIC, str(WORKSPACE))
    door.scope = "memory:read"
    body = _modern_request(
        "tools/call",
        name="append_memory",
        arguments={"content": "c", "idempotency_key": "k"},
    )
    for _ in range(40):
        answer = await door.send(body, headers=_modern_headers(body))
        assert answer.status == 403
        assert b"insufficient_scope" in (answer.header(b"www-authenticate") or b"")
    read = _modern_request("tools/list")
    assert (await door.send(read, headers=_modern_headers(read))).status == 200
    assert (door.counters.of("refused"), door.counters.of("client")) == ({}, {})
    assert list(door.counters.of("user").values()) == [41]


async def test_a_lookup_that_fails_is_no_refused_token(door: Door) -> None:
    assert await door.statuses(40, BROKEN) == [503] * 40
    assert len(door.lookups) == 40
    assert door.counters.values == {}


# -------------------------------------------------------------- refusals per address


async def test_many_refusals_of_one_address_write_one_line(door: Door) -> None:
    seen = []
    for number in range(PROFILE_MCP_REFUSED_CLIENT_WARNING + 1):
        assert (await door.send(PING, f"opaque-token-{number}")).status == 401
        seen.append(len(door.events("mcp_refused_requests_high")))
    assert seen == [0] * 299 + [1, 1]
    (line,) = door.events()
    ((key, count),) = door.counters.of("client").items()
    assert count == 301
    assert line == {
        "event": "mcp_refused_requests_high",
        "log_level": "warning",
        "profile": "second",
        "client": key.split(":")[4][:16],
        "count": 300,
        "window_seconds": 60,
    }


async def test_the_answers_of_a_held_token_count_for_the_address(door: Door) -> None:
    assert await door.statuses(301, "opaque-unknown-token") == [401] * 30 + [429] * 271
    assert len(door.events("mcp_refused_requests_high")) == 1
    assert len(door.lookups) == 30


async def test_a_request_without_an_address(door: Door) -> None:
    assert await door.statuses(31, "opaque-unknown-token", address=None) == [401] * 30 + [429]
    assert (await door.send(PING, address=None)).status == 200


# --------------------------------------------------------------------- report mode


async def test_report_mode_refuses_nothing(door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    _report(monkeypatch)
    for _ in range(LIMIT + 2):
        answer = await door.send(PING)
        assert (answer.status, answer.headers) == (200, [])
    first, second = door.events()
    assert {first["event"], second["event"]} == {"request_limit_would_refuse"}
    assert [first["count"], second["count"]] == [LIMIT + 1, LIMIT + 2]
    # Both steps of a batch are over: one line, for the first.
    assert (await door.send([PING] * 5)).status == 200
    assert [line["count"] for line in door.events()[2:]] == [LIMIT + 3]
    assert list(door.counters.of("user").values()) == [LIMIT + 7]


async def test_report_mode_names_a_batch_over_the_limit(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    _report(monkeypatch)
    assert (await door.send([PING] * 5)).status == 200
    assert [(line["event"], line["count"]) for line in door.events()] == [
        ("request_limit_would_refuse", 5)
    ]
    assert door.handled == 1


async def test_report_mode_looks_up_a_refused_token(
    door: Door, monkeypatch: pytest.MonkeyPatch
) -> None:
    _report(monkeypatch)
    assert await door.statuses(32, "opaque-unknown-token") == [401] * 32
    assert len(door.lookups) == 32
    assert [(line["event"], line["quota"], line["count"]) for line in door.events()] == [
        ("request_limit_would_refuse", "mcp_refused_token", 30),
        ("request_limit_would_refuse", "mcp_refused_token", 31),
    ]


# -------------------------------------------------------------- a limit that fails

Ask = Callable[[Door], Awaitable[Answer]]


async def _batch(door: Door) -> Answer:
    return await door.send([PING] * 50)


async def _unknown(door: Door) -> Answer:
    return await door.send(PING, "opaque-unknown-token")


FAILURES = pytest.mark.parametrize(
    ("name", "ask", "status", "calls", "quota", "kind"),
    [
        ("read", _batch, 200, ["read"], "mcp_refused_token", "refused"),
        ("increment", _batch, 200, ["read", "increment"], "mcp_per_minute", "user"),
        ("incrby", _batch, 200, ["read", "increment", "incrby"], "mcp_per_minute", "user"),
        ("read", _unknown, 401, ["read"], "mcp_refused_token", "refused"),
        ("increment", _unknown, 401, ["read", "increment"], "mcp_refused_token", "refused"),
    ],
)


@FAILURES
async def test_redis_that_cannot_be_reached(
    door: Door,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    ask: Ask,
    status: int,
    calls: list[str],
    quota: str,
    kind: str,
) -> None:
    # Two: the second step of the batch would be over the limit.
    monkeypatch.setitem(TIER_RATE_LIMITS, PlanName.FREE, RateLimitConfig(2))
    door.counters.down[name] = RedisError("Redis is down")
    assert (await ask(door)).status == status
    # One wait and one line, whatever the request would still have counted.
    assert [called for called, _key in door.counters.calls] == calls
    (line,) = door.events()
    assert (line["event"], line["quota"]) == ("quota_check_failed_open", quota)
    assert line["key_prefix"] == door.counters.calls[-1][1].rsplit(":", 1)[0]
    assert line["key_prefix"].split(":")[3] == kind
    assert line["path"] == "/mcp/"
    assert line["user_id"] == ("user-1" if kind == "user" else None)


async def test_the_count_of_an_address_that_fails(door: Door, monkeypatch) -> None:
    counted = door.counters.increment

    async def increment(key: str, ttl: int | None = None) -> int:
        if ":client:" in key:
            raise RedisError("Redis is down")
        return await counted(key, ttl)

    monkeypatch.setattr(request_limits, "increment_counter", increment)
    assert (await _unknown(door)).status == 401
    (line,) = door.events()
    assert (line["event"], line["quota"]) == ("quota_check_failed_open", "mcp_refused_client")


@FAILURES
async def test_an_error_in_the_limit_breaks_no_request(
    door: Door,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    ask: Ask,
    status: int,
    calls: list[str],
    quota: str,
    kind: str,
) -> None:
    del quota, kind
    monkeypatch.setitem(TIER_RATE_LIMITS, PlanName.FREE, RateLimitConfig(2))
    door.counters.down[name] = ValueError("a detail")
    assert (await ask(door)).status == status
    assert [called for called, _key in door.counters.calls] == calls
    assert door.events() == [
        {
            "event": "mcp_profile_limit_failed",
            "log_level": "error",
            "profile": "second",
            "error": "ValueError",
        }
    ]


# ---------------------------------------------------------------- the default host


@ERAS
async def test_the_default_host_counts_nothing(
    door: Door, monkeypatch: pytest.MonkeyPatch, era_name: str
) -> None:
    async def workspace(_user_id: str) -> None:
        return None

    monkeypatch.setattr(transport, "_get_user_workspace_id", workspace)
    monkeypatch.setattr(
        "mcp_server.profile_limits.ProfileRequestLimits.__init__",
        lambda *_args, **_kwargs: pytest.fail("the limits were built"),
    )
    for _ in range(40):
        assert (await door.first(era_name, "opaque-unknown-token", host=DEFAULT_HOST)).status == 401
    assert len(door.lookups) == 40
    assert door.counters.calls == []


# ------------------------------------------------------------ the header's one token


@pytest.mark.parametrize(
    ("header", "token"),
    [
        (b"Bearer abc", "abc"),
        ("Bearer abc", "abc"),
        (b"bEaReR \t abc  ", "abc"),
        (b"Basic abc", "Invalid authorization header format. Expected: Bearer {token}"),
        (b"  ", "Invalid authorization header format. Expected: Bearer {token}"),
        (b"Bearer", "Malformed Authorization header: the Bearer token is empty"),
        (b"Bearer a b", "Malformed Authorization header: the Bearer token contains whitespace"),
        (b"Bearer \xff", "Malformed Authorization header: not valid UTF-8"),
    ],
)
async def test_the_token_of_a_header(header: bytes | str, token: str) -> None:
    if token == "abc":
        assert bearer_token(header) == token
        return
    with pytest.raises(AuthenticationError) as refused:
        bearer_token(header)
    assert str(refused.value) == token
    assert type(refused.value) is AuthenticationError
