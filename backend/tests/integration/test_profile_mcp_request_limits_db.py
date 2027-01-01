"""The request limits of a host profile's MCP endpoint, on PostgreSQL and Redis (#3428).

The endpoint, its account and its client are those of
``test_mcp_profile_endpoint_db.py``. The rules, one by one, are in
``tests/mcp_server/test_profile_request_limits.py``.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update
from structlog.testing import capture_logs

from auth.host_profile_access import add_account_host_profile
from auth.session import SESSION_COOKIE_NAME
from config.plan_tiers import PlanName
from config.rate_limits import (
    PROFILE_MCP_REFUSED_TOKEN_LIMIT,
    TIER_RATE_LIMITS,
    RateLimitConfig,
)
from config.settings import get_settings
from models.auth import UsageStats, Workspace
from services import request_limits
from tests._request_limits import limit_commands
from tests.integration._oauth_profile_pins import Recorded
from tests.integration.test_mcp_profile_endpoint_db import (
    BROWSER,
    ERAS,
    INITIALIZE,
    LOOKUP,
    Client,
    Served,
    second,
    served,
    world,
)
from tests.integration.test_oauth_profile_authorize_db import RESOURCE

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["second", "served", "world"]

LIMIT = 3
PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
ACCESS = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]
ACCEPTED = [*LOOKUP, *ACCESS, "SELECT workspaces", "SELECT contexts", "SELECT workspaces"]
COMMANDS = [("get", "refused")]


def _moved(kind: str, *, first: bool) -> list[tuple[str, str]]:
    return [("incr", kind), ("ttl", kind), *([("expire", kind)] if first else [])]


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The minute of the limits; it moves only when a test moves it."""
    now = [datetime(2030, 1, 2, 12, 0, 30)]
    monkeypatch.setattr("mcp_server.profile_limits.utcnow", lambda: now[0])
    monkeypatch.setitem(TIER_RATE_LIMITS, PlanName.FREE, RateLimitConfig(LIMIT))
    monkeypatch.setattr(get_settings(), "request_limits_mode", "enforce")
    return now


async def _post(served: Served, body: Any, client: Client) -> Recorded:
    return await served.second.world.record("POST", client.url, json=body, headers=client.sent())


async def _counters(served: Served, pattern: str) -> dict[str, int]:
    redis = served.second.world.redis.fake
    return {key: int(await redis.get(key)) async for key in redis.scan_iter(match=pattern)}


# ------------------------------------------------- the statements and the commands


@ERAS
async def test_accepted_requests(served: Served, era: str) -> None:
    client = Client(served, era, await served.token())
    for first in (True, False):
        seen = await client.record("ping")
        assert (seen.status, seen.statements, seen.store) == (200, ACCEPTED, [])
        assert limit_commands(seen.redis) == COMMANDS + _moved("user", first=first)
        assert not [name for name in seen.headers if "ratelimit" in name]
    ((key, count),) = (await _counters(served, "rate_limit:mcp:*")).items()
    account = served.second.world.user_id
    assert key == f"rate_limit:mcp:second:user:{account}:minute:2030-01-02-12-00"
    assert count == 2
    assert 0 < await served.second.world.redis.fake.ttl(key) <= 60


async def test_a_batch(served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TIER_RATE_LIMITS, PlanName.FREE, RateLimitConfig(6))
    client = Client(served, "session", await served.token())
    await client.open()
    seen = await _post(served, [PING] * 3, client)
    assert (seen.status, len(seen.body), seen.statements) == (200, 3, ACCEPTED)
    further = [("incrby", "user"), ("ttl", "user")]
    assert limit_commands(seen.redis) == COMMANDS + _moved("user", first=False) + further
    assert list((await _counters(served, "rate_limit:mcp:*:user:*")).values()) == [4]

    # Seven with this one: no message runs.
    append = {"name": "append_memory", "arguments": {"content": "c", "idempotency_key": "k"}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": append}
    over = await _post(served, [call, PING, PING], client)
    assert (over.status, over.body["error"]) == (429, "rate_limit_exceeded")
    assert over.statements == ACCEPTED
    assert await served.written() == []


@ERAS
async def test_a_refused_token(served: Served, era: str) -> None:
    client = Client(served, era, "opaque-unknown-token")
    for number in range(PROFILE_MCP_REFUSED_TOKEN_LIMIT):
        seen = await client.record("ping")
        assert (seen.status, seen.statements, seen.store) == (401, LOOKUP, [])
        first = number == 0
        assert limit_commands(seen.redis) == (
            COMMANDS + _moved("refused", first=first) + _moved("client", first=first)
        )
    held = await client.record("ping")
    assert (held.status, held.statements, held.store) == (429, [], [])
    assert limit_commands(held.redis) == COMMANDS + _moved("client", first=False)


@ERAS
async def test_requests_that_count_nothing(served: Served, era: str) -> None:
    world = served.second.world
    client = Client(served, era)
    sent = client.built("ping")
    cookie = (b"cookie", f"{SESSION_COOKIE_NAME}={served.second.sid}".encode())
    token = await served.token()
    good = (b"authorization", f"Bearer {token}".encode())
    for extra in (
        [],
        [cookie],
        [good, good],
        [(b"authorization", b"Basic x")],
        [(b"authorization", b"Bearer a b")],
    ):
        headers = [*sent["headers"].items(), *extra]
        seen = await world.record("POST", RESOURCE, json=sent["json"], headers=headers)
        assert (seen.status, seen.statements, seen.store, seen.redis) == (401, [], [], [])
    # The other host of the entry, and an origin that is not allowed.
    client.token = token
    client.url = f"{BROWSER}/mcp"
    seen = await client.record("ping")
    assert (seen.status, seen.statements, seen.redis) == (404, [], [])
    headers = [*sent["headers"].items(), good, (b"origin", b"https://other.example.test")]
    seen = await world.record("POST", RESOURCE, json=sent["json"], headers=headers)
    assert (seen.status, seen.statements, seen.redis) == (403, [], [])


# ------------------------------------------------------------------ who and how many


async def test_two_clients_of_an_account_share_the_limit_of_its_plan(served: Served) -> None:
    world, second = served.second.world, served.second
    web = Client(served, "stateless", await served.token())
    other = Client(served, "stateless", await served.token(client=second.secret))
    answers = [(await client.ask("ping")) for client in (web, other, web, other)]
    assert [answer.status_code for answer in answers] == [200, 200, 200, 429]
    over = answers[-1]
    assert over.headers["retry-after"] == "60"
    assert over.headers["x-ratelimit-limit"] == str(LIMIT)
    assert over.headers["x-ratelimit-remaining"] == "0"
    assert int(over.headers["x-ratelimit-reset"]) > 0
    assert not {"www-authenticate", "mcp-session-id"} & set(over.headers)
    assert over.json() == {
        "error": "rate_limit_exceeded",
        "error_description": "Too many requests. Retry after 60 seconds.",
    }

    async with world.maker() as session:
        await session.execute(
            update(Workspace).where(Workspace.id == served.workspace).values(plan_name="basic")
        )
        await session.commit()
    assert (await web.ask("ping")).status_code == 200


async def test_a_refused_call_runs_and_records_nothing(served: Served) -> None:
    world = served.second.world
    client = Client(served, "stateless", await served.token())

    async def used() -> int | None:
        async with world.maker() as session:
            return await session.scalar(
                select(func.count())
                .select_from(UsageStats)
                .where(UsageStats.user_id == world.user_id)
            )

    async def day() -> dict[str, int]:
        found = await _counters(served, "*")
        return {key: value for key, value in found.items() if not key.startswith("rate_limit:mcp:")}

    for number in range(LIMIT):
        await client.tool("append_memory", content=f"note {number}", idempotency_key=str(number))
    before = (await used(), await day(), len(await served.written()))
    assert before[2] == LIMIT
    arguments = {"content": "one more", "idempotency_key": "more"}
    answer = await client.ask("tools/call", {"name": "append_memory", "arguments": arguments})
    assert answer.status_code == 429
    assert (await used(), await day(), len(await served.written())) == before


async def test_the_web_and_the_endpoint_count_apart(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = served.second.world
    web_key = f"rate_limit:user:{world.user_id}:*"
    mcp_key = f"rate_limit:mcp:second:user:{world.user_id}:*"
    client = Client(served, "stateless", await served.token())
    for _ in range(LIMIT):
        assert (await client.ask("ping")).status_code == 200
    assert await _counters(served, web_key) == {}

    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={served.second.sid}"}
    page = await world.request("GET", f"{BROWSER}/api/v1/auth/me", headers=cookie)
    assert page.status_code == 200, page.text
    assert sum((await _counters(served, web_key)).values()) == 1
    assert list((await _counters(served, mcp_key)).values()) == [LIMIT]
    assert (await client.ask("ping")).status_code == 429
    assert sum((await _counters(served, web_key)).values()) == 1


# -------------------------------------------------------- access, and a failed read


async def test_access_that_ends_and_is_given_back(served: Served, clock: list[datetime]) -> None:
    world = served.second.world
    client = Client(served, "session", await served.token())
    await client.open()
    session_id = client.session
    await served.second.withdraw()
    for _ in range(PROFILE_MCP_REFUSED_TOKEN_LIMIT):
        refused = await client.record("ping")
        assert (refused.status, refused.body["error"]) == (403, "access_denied")
        assert refused.statements == [*LOOKUP, *ACCESS]
    assert (await client.ask("ping")).status_code == 429

    async with world.maker() as session:
        await add_account_host_profile(session, world.user_id, "second", via="operator")
        await session.commit()
    assert (await client.ask("ping")).status_code == 429
    clock[0] += timedelta(minutes=1)
    assert (await client.ask("ping")).status_code == 200
    assert client.session == session_id


@pytest.mark.parametrize("failure", ["error", "statement"])
async def test_a_plan_that_cannot_be_read(
    served: Served, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    async def fails(db: Any, _workspace_id: Any) -> Any:
        if failure == "error":
            raise ValueError("a detail")
        # A real failure of the database, on the session of the request.
        await db.execute(text("SELECT 1 FROM no_such_table"))

    client = Client(served, "session", await served.token())
    with monkeypatch.context() as patched, capture_logs() as logs:
        patched.setattr(request_limits, "workspace_allowance", fails)
        answer = await client.ask("initialize", INITIALIZE)
        assert answer.status_code == 200
        client.session = answer.headers["mcp-session-id"]
        for _ in range(LIMIT + 1):
            assert (await client.tool("list_memories"))["total"] == 0
    unread = [line for line in logs if line["event"] == "mcp_profile_plan_unread"]
    assert len(unread) == LIMIT + 2
    error = "ValueError" if failure == "error" else "ProgrammingError"
    assert unread[0] == {
        "event": "mcp_profile_plan_unread",
        "log_level": "error",
        "error": error,
    }
    assert await _counters(served, "rate_limit:mcp:*") == {}
