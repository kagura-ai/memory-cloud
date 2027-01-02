"""Per-account request limits through the whole application, on real rows and counters.

Requests go through ``api.main.app`` with its own middleware order, a session
cookie (a stub session store behind the real session middleware) or a real API
key or OAuth access token, PostgreSQL and Redis. The numbers come from
``config.plan_tiers`` and ``config.rate_limits``; the day counters are set near
their limit instead of being walked up to it.
"""

from __future__ import annotations

import dataclasses
import secrets
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from sqlalchemy import delete, update

import api.main as api_main
import db.base as db_base
from api.main import app
from auth.api_keys import APIKeyManager
from auth.oauth2_server import hash_oauth_token
from config import rate_limits
from config.plan_tiers import PLAN_TIERS, PlanName
from config.settings import get_settings
from db.base import get_db
from db.redis import get_redis_client
from models.auth import APIKey, OAuth2Client, OAuth2Token, Workspace
from services import request_limits
from tests.auth._host_profiles import SECOND, use_profiles
from utils.datetime import utcnow
from utils.exceptions import RedisError

from ._slot_world import SlotWorld, StatementRecorder

pytestmark = pytest.mark.asyncio(loop_scope="session")

ORIGIN = "http://localhost:3000"
GENERAL = "/api/v1/workspace/stats"  # session or Bearer, general REST
CONTEXTS = "/api/v1/contexts"  # session only
MEMORY = "/api/v1/memory/list"  # session or Bearer, the memory quota


class _Sessions:
    """The session store behind the real ``SessionMiddleware``: cookie -> user."""

    def __init__(self) -> None:
        self.by_id: dict[str, dict[str, str]] = {}

    def add(self, user_id: str, role: str = "user") -> dict[str, str]:
        sid = uuid4().hex
        self.by_id[sid] = {
            "user_id": user_id,
            "sub": user_id,
            "email": f"{user_id}@example.com",
            "role": role,
        }
        return {"Cookie": f"kagura_session={sid}"}

    def get_session(
        self, session_id: str, update_access: bool = True, *, expected_profile: str | None = None
    ) -> dict | None:
        return self.by_id.get(session_id)


@dataclass
class Limits:
    world: SlotWorld
    client: httpx.AsyncClient
    sessions: _Sessions
    user: str
    workspace: UUID
    session: dict[str, str]
    key: dict[str, str]
    oauth: dict[str, str]

    async def plan(self, name: str, **values: int) -> None:
        async with self.world.maker() as s:
            await s.execute(
                update(Workspace)
                .where(Workspace.id == self.workspace)
                .values(plan_name=name, **values)
            )
            await s.commit()

    async def set_day(self, mode: str, count: int) -> None:
        await get_redis_client().set(self.day_key(mode), count, ex=600)

    async def day(self, mode: str) -> int:
        return int(await get_redis_client().get(self.day_key(mode)) or 0)

    def day_key(self, mode: str) -> str:
        return f"quota:ws:{self.workspace}:{mode}:{utcnow().date().isoformat()}"

    async def minutes(self) -> dict[str, int]:
        """The account's per-minute counters: bucket -> count."""
        client = get_redis_client()
        found = {}
        async for key in client.scan_iter(match=f"rate_limit:user:{self.user}:*"):
            found[key.split(":")[3]] = int(await client.get(key))
        return found

    async def get(self, url: str, headers: dict[str, str]) -> httpx.Response:
        return await self.client.get(url, headers=headers)


async def _forget(user: str) -> None:
    client = get_redis_client()
    async for key in client.scan_iter(match=f"rate_limit:user:{user}:*"):
        await client.delete(key)


@pytest_asyncio.fixture(loop_scope="session")
async def limits(slot_world: SlotWorld, monkeypatch) -> AsyncIterator[Limits]:
    world = slot_world
    user = await world.user("limits")
    workspace = await world.workspace(user, current=True)
    token = f"oauth_{secrets.token_urlsafe(24)}"
    client_id = f"limits-{uuid4().hex}"
    async with world.maker() as s:
        key, _ = await APIKeyManager(s).create_key(
            name="limits", user_id=user, workspace_id=workspace
        )
        s.add(
            OAuth2Client(
                client_id=client_id,
                client_name="limits",
                client_secret_hash="unused",
                redirect_uris=["https://client.example.test/callback"],
                grant_types=["authorization_code"],
                response_types=["code"],
                scope="memory:read memory:write",
                provider="custom",
            )
        )
        await s.flush()
        s.add(
            OAuth2Token(
                client_id=client_id,
                user_id=user,
                access_token=hash_oauth_token(token),
                scope="memory:read memory:write",
                issued_at=utcnow(),
                expires_in=3600,
            )
        )
        await s.commit()

    async def _db():
        async with world.maker() as session:
            yield session

    sessions = _Sessions()
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    app.dependency_overrides[get_db] = _db
    # One clock minute for the whole test: a run across a minute boundary
    # would start a new counter.
    now = utcnow()
    monkeypatch.setattr(request_limits, "utcnow", lambda: now)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield Limits(
                world=world,
                client=client,
                sessions=sessions,
                user=user,
                workspace=workspace,
                session=sessions.add(user),
                key={"Authorization": f"Bearer {key}"},
                oauth={"Authorization": f"Bearer {token}"},
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        await _forget(user)
        async with world.maker() as s:
            await s.execute(delete(APIKey).where(APIKey.user_id == user))
            await s.execute(delete(OAuth2Client).where(OAuth2Client.client_id == client_id))
            await s.commit()


@pytest.fixture
def small(monkeypatch) -> Callable[[int], None]:
    """Give every plan the same small per-minute limit."""

    def _set(limit: int) -> None:
        for plan in PlanName:
            monkeypatch.setitem(
                rate_limits.TIER_RATE_LIMITS, plan, rate_limits.RateLimitConfig(limit)
            )

    return _set


@pytest.fixture
def report(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "request_limits_mode", "report")


def _codes(answers: list[httpx.Response]) -> list[int]:
    return [answer.status_code for answer in answers]


# ---------------------------------------------------------------------------
# Per minute
# ---------------------------------------------------------------------------


async def test_a_session_is_refused_after_its_per_minute_limit(limits, small):
    small(3)
    headers = {**limits.session, "Origin": ORIGIN}
    answers = [await limits.get(GENERAL, headers) for _ in range(4)]
    assert _codes(answers) == [200, 200, 200, 429]
    assert [a.headers["x-ratelimit-remaining"] for a in answers] == ["2", "1", "0", "0"]
    refused = answers[-1]
    assert refused.headers["x-ratelimit-limit"] == "3"
    assert int(refused.headers["x-ratelimit-reset"]) > 0
    assert refused.headers["retry-after"] == "60"
    # The browser can read the answer.
    assert refused.headers["access-control-allow-origin"] == ORIGIN
    exposed = refused.headers["access-control-expose-headers"].lower().split(", ")
    assert {"retry-after", *(h for h in refused.headers if h.startswith("x-ratelimit"))} <= set(
        exposed
    )
    body = refused.json()
    assert body["error"] == "RATE-001"
    assert body["details"] == {
        "retry_after": 60,
        "limit": 3,
        "remaining": 0,
        "reset": int(refused.headers["x-ratelimit-reset"]),
    }


@pytest.mark.parametrize("credential", ["key", "oauth"])
async def test_a_bearer_caller_is_refused_after_its_per_minute_limit(limits, small, credential):
    await limits.plan("pro")
    small(2)
    answers = [await limits.get(GENERAL, getattr(limits, credential)) for _ in range(3)]
    assert _codes(answers) == [200, 200, 429]
    assert [a.headers["x-ratelimit-remaining"] for a in answers] == ["1", "0", "0"]
    assert answers[-1].headers["retry-after"] == "60"
    assert answers[-1].json()["error"] == "RATE-001"
    assert answers[-1].json()["details"]["limit"] == 2
    # The refused request spent nothing of the day.
    assert await limits.day("rest") == 2


@pytest.mark.parametrize(
    ("profile", "host", "general"),
    [
        pytest.param("second", "testserver", 401, id="second-on-the-default-host"),
        # An additional profile does not serve the first route (#3425), and the second to
        # a session only.
        pytest.param(None, "second.example.org", 404, id="default-on-the-host-of-second"),
        pytest.param("second", "second.example.org", 404, id="second-on-its-own-host"),
    ],
)
async def test_a_refused_access_token_counts_for_no_account(
    limits, monkeypatch, profile, host, general
):
    """A token that is not accepted on the request's host profile (#3408)."""
    use_profiles(monkeypatch, SECOND)
    async with limits.world.maker() as s:
        await s.execute(
            update(OAuth2Token)
            .where(OAuth2Token.user_id == limits.user)
            .values(host_profile=profile)
        )
        await s.commit()
    for url, status in ((GENERAL, general), (MEMORY, 401)):
        answer = await limits.get(url, {**limits.oauth, "Host": host})
        assert answer.status_code == status
        assert not [name for name in answer.headers if name.startswith("x-ratelimit")]
    assert await limits.minutes() == {}
    assert (await limits.day("rest"), await limits.day("mcp")) == (0, 0)


async def test_the_callers_of_one_account_share_one_counter(limits, small):
    await limits.plan("pro")
    small(2)
    answers = [
        await limits.get(GENERAL, headers) for headers in (limits.session, limits.key, limits.oauth)
    ]
    assert _codes(answers) == [200, 200, 429]


async def test_a_request_with_a_session_and_a_key_counts_once(limits):
    await limits.plan("pro")
    answer = await limits.get(GENERAL, {**limits.session, **limits.key})
    assert answer.status_code == 200
    assert await limits.minutes() == {"minute": 1}
    assert await limits.day("rest") == 1


async def test_an_endpoint_group_has_a_counter_of_its_own(limits):
    for _ in range(3):
        assert (await limits.get(GENERAL, limits.session)).status_code == 200
    contexts = await limits.client.post(CONTEXTS, headers=limits.session, json={})
    assert contexts.status_code == 422
    assert contexts.headers["x-ratelimit-limit"] == "50"
    assert contexts.headers["x-ratelimit-remaining"] == "49"
    assert await limits.minutes() == {"minute": 3, "minute-contexts": 1}


async def test_reads_of_a_context_spend_the_limit_of_the_plan(limits):
    answers = [await limits.get(CONTEXTS, limits.session) for _ in range(51)]
    assert _codes(answers) == [200] * 51
    assert answers[-1].headers["x-ratelimit-limit"] == "100"
    assert await limits.minutes() == {"minute": 51}


async def test_the_signed_in_account_can_be_read_more_often_than_sign_in_writes(limits):
    answers = [await limits.get("/api/v1/auth/me", limits.session) for _ in range(12)]
    assert _codes(answers) == [200] * 12
    assert answers[-1].headers["x-ratelimit-limit"] == "100"


# ---------------------------------------------------------------------------
# Per day
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("credential", ["key", "oauth"])
@pytest.mark.parametrize(
    ("plan", "limit"), [("free", 100), ("basic", 1000), ("pro", 5000), ("promax", 25000)]
)
async def test_the_rest_quota_of_the_day(limits, credential, plan, limit):
    await limits.plan(plan)
    await limits.set_day("rest", limit - 1)
    headers = getattr(limits, credential)
    assert (await limits.get(GENERAL, headers)).status_code == 200
    refused = await limits.get(GENERAL, headers)
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "86400"
    body = refused.json()
    assert body["error"] == "QUOTA-001"
    assert body["details"] == {
        "gate": "quota",
        "quota_type": "api_rest_daily",
        "retry_after": 86400,
    }


async def test_an_add_on_raises_the_quota_of_the_day(limits):
    await limits.plan("basic", addon_rest_quota_bonus=10)
    await limits.set_day("rest", 1009)
    assert (await limits.get(GENERAL, limits.key)).status_code == 200
    assert (await limits.get(GENERAL, limits.key)).status_code == 429


@pytest.fixture
def no_rest_calls(monkeypatch):
    """A Free plan without REST calls outside the memory routes."""
    tier = dataclasses.replace(PLAN_TIERS[PlanName.FREE], rest_calls_per_day=0)
    monkeypatch.setitem(PLAN_TIERS, PlanName.FREE, tier)


@pytest.mark.usefixtures("no_rest_calls")
@pytest.mark.parametrize("credential", ["key", "oauth"])
async def test_a_plan_without_rest_calls_refuses_a_bearer_caller(limits, credential):
    refused = await limits.get(GENERAL, getattr(limits, credential))
    assert refused.status_code == 429
    body = refused.json()
    assert body["message"] == "The S plan does not include REST API calls."
    assert body["details"]["quota_type"] == "api_rest_daily"
    assert await limits.day("rest") == 0


async def test_the_web_ui_spends_no_rest_calls_of_the_day(limits):
    assert (await limits.get(GENERAL, limits.session)).status_code == 200
    await limits.plan("basic")
    await limits.set_day("rest", 1000)
    assert (await limits.get(GENERAL, limits.session)).status_code == 200
    assert await limits.day("rest") == 1000


async def test_memory_routes_spend_the_memory_quota_for_every_caller(limits):
    await limits.set_day("mcp", 997)
    for headers in (limits.session, limits.key, limits.oauth):
        assert (await limits.get(MEMORY, headers)).status_code == 200
    for headers in (limits.session, limits.key, limits.oauth):
        refused = await limits.get(MEMORY, headers)
        assert refused.status_code == 429
        assert refused.json()["details"]["quota_type"] == "api_mcp_daily"
        assert refused.headers["retry-after"] == "86400"


# ---------------------------------------------------------------------------
# Report mode
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("report")
async def test_report_mode_counts_and_logs_and_refuses_nothing(limits, small):
    await limits.plan("basic")
    small(2)
    await limits.set_day("rest", 999)
    with structlog.testing.capture_logs() as logs:
        answers = [await limits.get(GENERAL, limits.key) for _ in range(4)]
    assert _codes(answers) == [200] * 4
    assert not [name for a in answers for name in a.headers if name.startswith("x-ratelimit")]
    seen = [
        (line["quota"], line["count"], line["limit"], line["caller"], line["plan"])
        for line in logs
        if line["event"] == "request_limit_would_refuse"
    ]
    assert seen == [
        ("daily_rest", 1001, 1000, "api_key", "basic"),
        ("per_minute", 3, 2, "api_key", "basic"),
        ("per_minute", 4, 2, "api_key", "basic"),
    ]
    assert await limits.minutes() == {"minute": 4}
    # As with enforcement, a request over the minute is not counted for the day.
    assert await limits.day("rest") == 1001


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("credential", ["key", "oauth"])
async def test_report_mode_logs_a_request_with_two_credentials_once(limits, small, credential):
    await limits.plan("basic")
    small(0)
    with structlog.testing.capture_logs() as logs:
        await limits.get(GENERAL, {**limits.session, **getattr(limits, credential)})
    would = [line for line in logs if line["event"] == "request_limit_would_refuse"]
    assert [(line["quota"], line["caller"]) for line in would] == [("per_minute", "session")]


@pytest.mark.usefixtures("report", "no_rest_calls")
async def test_report_mode_logs_a_plan_without_rest_calls(limits):
    with structlog.testing.capture_logs() as logs:
        assert (await limits.get(GENERAL, limits.key)).status_code == 200
    would = [line for line in logs if line["event"] == "request_limit_would_refuse"]
    assert [(line["quota"], line["limit"]) for line in would] == [("daily_rest", 0)]


# ---------------------------------------------------------------------------
# Not counted
# ---------------------------------------------------------------------------


async def test_requests_without_an_account_are_not_counted(limits, small):
    small(0)
    for headers in ({}, {"Cookie": "kagura_session=unknown"}, {"Authorization": "Bearer kagura_x"}):
        answer = await limits.get(GENERAL, headers)
        assert answer.status_code == 401
        assert "x-ratelimit-limit" not in answer.headers
    assert await limits.minutes() == {}


async def test_a_preflight_is_not_counted(limits, small):
    small(0)
    answer = await limits.client.options(
        GENERAL,
        headers={**limits.session, "Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert answer.status_code == 200
    assert await limits.minutes() == {}


@pytest.mark.parametrize(
    "path", ["/health", "/mcp", "/mcp/", "/mcp/w/w1", "/mcp/public/p1", "/api/v1/public/x/info"]
)
async def test_surfaces_with_limits_of_their_own_are_not_counted(limits, small, path):
    small(0)
    for headers in (limits.session, limits.key):
        answer = await limits.get(path, headers)
        assert answer.status_code != 429
        assert "x-ratelimit-limit" not in answer.headers
    assert await limits.minutes() == {}
    assert await limits.day("mcp") == 0


async def test_a_system_admin_session_is_not_counted(limits, small, monkeypatch):
    small(0)
    admin = limits.sessions.add(limits.user, role="admin")
    assert (await limits.get(GENERAL, admin)).status_code == 200
    assert await limits.minutes() == {}
    # The role is an ordinary account's where the admin surface is not served.
    monkeypatch.setattr(get_settings(), "system_admin_mode", "off")
    assert (await limits.get(GENERAL, admin)).status_code == 429


@pytest.mark.parametrize(
    ("setting", "path"),
    [
        ("system_admin_service_token", "/api/v1/admin/users"),
        (
            "audit_reader_token",
            "/api/v1/audit/export?trail=audit_logs"
            "&from=2026-01-01T00:00:00Z&to=2026-01-01T00:01:00Z",
        ),
    ],
)
async def test_a_service_credential_beside_a_session_is_not_counted(
    limits, small, monkeypatch, setting, path
):
    small(0)
    token = secrets.token_urlsafe(32)
    monkeypatch.setattr(get_settings(), "system_admin_mode", "service")
    monkeypatch.setattr(get_settings(), setting, token)
    operator = {**limits.session, "X-Operator-Email": "operator@example.com"}
    answer = await limits.get(path, {**operator, "Authorization": f"Bearer {token}"})
    assert answer.status_code == 200
    assert await limits.minutes() == {}
    # Another bearer value leaves the request the session's.
    other = await limits.get(GENERAL, {**operator, "Authorization": "Bearer other"})
    assert other.status_code == 429


async def test_an_unreadable_counter_refuses_nothing(limits, small, monkeypatch):
    small(0)

    async def down(key, ttl=None):
        raise RedisError("Failed to increment counter")

    monkeypatch.setattr(request_limits, "increment_counter", down)
    for headers in (limits.session, limits.key):
        with structlog.testing.capture_logs() as logs:
            assert (await limits.get(GENERAL, headers)).status_code == 200
        assert [line["quota"] for line in logs if line["event"] == "quota_check_failed_open"] == [
            "per_minute"
        ]


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("credential", ["session", "key", "oauth"])
async def test_a_counted_request_runs_one_statement_more(
    limits, async_engine, monkeypatch, credential
):
    """One read of the workspace's plan columns, on every kind of caller."""
    await limits.plan("pro")
    headers = getattr(limits, credential)
    db_base._get_session_factory()  # the middleware's own engine
    await limits.get(GENERAL, headers)  # a key's first use writes its last-used time

    async def statements() -> list[str]:
        own = StatementRecorder(db_base.engine)
        with StatementRecorder(async_engine) as request, own:
            assert (await limits.get(GENERAL, headers)).status_code == 200
        return [s for s in request.statements + own.statements if "usage_stats" not in s]

    counted = await statements()
    monkeypatch.setattr(request_limits, "should_rate_limit_path", lambda path: False)
    uncounted = await statements()
    extra = list((Counter(counted) - Counter(uncounted)).elements())
    assert len(counted) == len(uncounted) + 1
    assert len(extra) == 1
    assert extra[0].startswith("SELECT workspaces.id, workspaces.plan_name, ")
