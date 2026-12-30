"""Session requests and the host profile access decision on real rows (#3390).

- A deployment that lists a host profile (none can be enabled), the real
  decision: a request with a session cookie is answered as on a deployment
  that lists none, for one more statement and one more Redis command, on the
  REST API and on the MCP endpoint (through the application, where the session
  middleware decides and the endpoint's cookie sign-in takes its outcome).
- An account whose row for the profile ended is not a user on the next request
  of its session. The session record, its lifetime, the other account of the
  session and the account's session of another profile are untouched.

No test lets the reader open the application's database: its short session is
replaced by one on the test database.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import delete, func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import mcp_server.transport as transport
from api import main
from api.routes import auth as auth_routes
from auth import host_profile_access as access
from auth.host_profile_access import add_account_host_profile
from auth.session import SESSION_COOKIE_NAME
from mcp_server.auth import _verify_session_cookie
from models.account_host_profile import AccountHostProfile
from models.auth import User
from tests.api._profile_gate import probe_app
from tests.api._profile_requests import profile_request
from tests.api.test_session_mfa_gate import AGED_TTL, RENEWAL_TTL
from tests.auth._host_profiles import LISTED, SECOND, recording_store, use_profiles
from tests.auth._mfa_policy import no_policy_db, set_policy
from tests.integration._slot_world import StatementRecorder

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

Maker = async_sessionmaker[AsyncSession]
NewUser = Callable[[], Awaitable[str]]

DEFAULT_HOST = "app.example.org"
SECOND_HOST = "second.example.org"
EXEMPT = (("GET", "/api/v1/auth/accounts"), ("POST", "/api/v1/auth/accounts/switch"))


@pytest.fixture
def maker(async_engine) -> Maker:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def new_user(maker: Maker) -> AsyncIterator[NewUser]:
    """Makes committed accounts; deletes them afterwards (their rows cascade)."""
    created: list[str] = []

    async def _new() -> str:
        user_id = f"u_{uuid4().hex[:10]}"
        async with maker() as db:
            db.add(User(user_id=user_id, email=f"{user_id}@example.org", role="user"))
            await db.commit()
        created.append(user_id)
        return user_id

    yield _new
    async with maker() as db:
        await db.execute(delete(User).where(User.user_id.in_(created)))
        await db.commit()


@pytest.fixture(autouse=True)
def _the_real_decision_on_the_test_database(monkeypatch, maker: Maker) -> None:
    """The reader's own short session, on the test database; the sign-in policy off."""

    def _own() -> Any:
        @asynccontextmanager
        async def _cm():
            async with maker() as db:
                yield db

        return _cm()

    monkeypatch.setattr(access, "_access_db", _own)
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)


def _identity(user_id: str) -> dict[str, str]:
    return {
        "sub": user_id,
        "user_id": user_id,
        "email": f"{user_id}@example.org",
        "name": "A",
        "role": "user",
    }


async def _send(app: FastAPI, method: str, path: str, sid: str, host: str = DEFAULT_HOST) -> int:
    """One request, sent from the test's own event loop."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"http://{host}"
    ) as client:
        response = await client.request(
            method, path, headers={"cookie": f"{SESSION_COOKIE_NAME}={sid}"}
        )
    return response.status_code


def _shape(statements: list[str]) -> list[tuple[str, bool]]:
    """(first word, whether it names the access table) of each statement."""
    return [(s.split(" ", 1)[0], "account_host_profiles" in s) for s in statements]


# ------------------------------------------- a profile is listed, none is enabled


async def test_a_listed_profile_adds_one_read_and_one_get_to_a_rest_request(
    monkeypatch, async_engine, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, LISTED)
    user_id = await new_user()
    manager, redis = recording_store(monkeypatch, RENEWAL_TTL)
    sid = manager.create_session(_identity(user_id), amr="pwd")
    redis.commands.clear()
    app, seen = probe_app(manager)

    with StatementRecorder(async_engine) as recorder:
        assert await _send(app, "GET", "/probe", sid) == 200

    # The answer of a deployment that lists nothing.
    assert seen == [
        {
            "user": user_id,
            "user_id": user_id,
            "mfa_gate": "unset",
            "mfa_check": False,
            "profile_gate": "unset",
        }
    ]
    # The additional statements: one, the read of the account's rows.
    assert _shape(recorder.statements) == [("SELECT", True)], recorder.statements
    # The additional Redis commands: one, the first (the read that does not renew).
    # The other four are the list of a deployment that lists nothing
    # (``tests/api/test_request_paths_pins.py``).
    assert redis.commands == [
        ("get", f"session:{sid}"),
        ("get", f"session:{sid}"),
        ("expire", f"session:{sid}"),
        ("sadd", f"user_sessions:{user_id}"),
        ("expire", f"user_sessions:{user_id}"),
    ]


@pytest.mark.parametrize("listed", [False, True])
async def test_a_listed_profile_adds_one_read_and_one_get_to_an_mcp_request(
    monkeypatch, async_engine, new_user: NewUser, listed: bool
) -> None:
    """``POST /mcp`` through the application: the session middleware runs in
    front of the endpoint, and the endpoint signs the cookie in itself."""
    use_profiles(monkeypatch, *([LISTED] if listed else []))
    user_id = await new_user()
    manager, redis = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(main, "_session_middleware_manager", manager)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())
    monkeypatch.setattr(transport, "_get_user_workspace_id", AsyncMock(return_value=None))
    admitted: list[str] = []

    async def _after_the_sign_in(_scope, _receive, send, session, _headers) -> None:
        # The endpoint admitted the caller; what it then says is not the subject.
        admitted.append(session.user_id)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(transport, "handle_streamable_http_post", _after_the_sign_in)
    sid = manager.create_session(_identity(user_id), amr="pwd")
    redis.commands.clear()

    with StatementRecorder(async_engine) as recorder:
        assert await _send(main.app, "POST", "/mcp", sid) == 200

    assert admitted == [user_id]
    renewing_read = [
        ("get", f"session:{sid}"),
        ("expire", f"session:{sid}"),
        ("sadd", f"user_sessions:{user_id}"),
        ("expire", f"user_sessions:{user_id}"),
    ]
    # Without a listed profile: the middleware's read and the endpoint's, no statement.
    # A listed one adds one statement and one command, the first of each list.
    assert _shape(recorder.statements) == [("SELECT", True)] * listed, recorder.statements
    assert redis.commands == [("get", f"session:{sid}")] * listed + renewing_read * 2


async def test_the_mcp_cookie_reader_decides_when_no_middleware_did(
    monkeypatch, async_engine, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, LISTED)
    user_id = await new_user()
    manager, redis = recording_store(monkeypatch, RENEWAL_TTL)
    sid = manager.create_session(_identity(user_id), amr="pwd")
    redis.commands.clear()

    with StatementRecorder(async_engine) as recorder:
        answer = await _verify_session_cookie(f"{SESSION_COOKIE_NAME}={sid}".encode())

    # The answer of a deployment that lists nothing.
    assert answer == user_id
    assert _shape(recorder.statements) == [("SELECT", True)], recorder.statements
    assert redis.commands == [
        ("get", f"session:{sid}"),
        ("get", f"session:{sid}"),
        ("expire", f"session:{sid}"),
        ("sadd", f"user_sessions:{user_id}"),
        ("expire", f"user_sessions:{user_id}"),
    ]


async def test_an_account_switch_decides_on_the_requests_own_connection(
    monkeypatch, async_engine, maker: Maker, new_user: NewUser
) -> None:
    """One read in a SAVEPOINT; the reader's own session is not opened."""
    use_profiles(monkeypatch, LISTED)
    account, other = await new_user(), await new_user()
    manager, _redis = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    opened: list[str] = []
    monkeypatch.setattr(access, "_access_db", lambda: opened.append("session"))
    sid = manager.create_session(_identity(other), amr="pwd")
    assert manager.add_account(sid, _identity(account), amr="pwd")

    async with maker() as db:
        with StatementRecorder(async_engine) as recorder:
            answer = await auth_routes.switch_active_account(
                auth_routes.AccountSwitchRequest(user_id=other),
                profile_request(DEFAULT_HOST.encode(), cookies={SESSION_COOKIE_NAME: sid}),
                user=_identity(account),
                db=db,
            )

    assert answer == {"success": True, "active_user_id": other}
    assert opened == []
    assert _shape(recorder.statements) == [
        ("SAVEPOINT", False),
        ("SELECT", True),
        ("RELEASE", False),
    ], recorder.statements


# ------------------------------------------------------ a row that ends, real rows


async def test_a_session_is_held_once_the_accounts_row_ended(
    monkeypatch, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, SECOND)
    account, other = await new_user(), await new_user()
    # ``operator`` toward an additional profile writes the ``default`` row with
    # it: the account has an active row for both profiles. ``other`` has none.
    async with maker() as db:
        await add_account_host_profile(db, account, "second", via="operator")
        await db.commit()

    manager, redis = recording_store(monkeypatch, RENEWAL_TTL)
    # One browser session on the default profile: ``other`` signed in first,
    # ``account`` was added and is the active one.
    container = manager.create_session(_identity(other), amr="pwd")
    assert manager.add_account(container, _identity(account), amr="pwd")
    # The same account's session on the second profile.
    elsewhere = manager.create_session(_identity(account), amr="pwd", host_profile="second")
    key = f"session:{container}"
    app, seen = probe_app(manager, EXEMPT)

    # A first request: the row is active.
    assert await _send(app, "GET", "/probe", container) == 200
    assert seen[-1]["user"] == account and seen[-1]["profile_gate"] == "unset"

    async with maker() as db:
        await db.execute(
            update(AccountHostProfile)
            .where(
                AccountHostProfile.user_id == account,
                AccountHostProfile.host_profile == "default",
            )
            .values(state="ended", ended_at=func.now())
        )
        await db.commit()
    redis.fake.expire(key, AGED_TTL)
    redis.fake.expire(f"session:{elsewhere}", AGED_TTL)
    before = redis.fake.get(key)
    redis.commands.clear()

    # The next request: not a user. One read, so the lifetime is not renewed, and
    # the record is the same bytes (the other account is still in it).
    assert await _send(app, "GET", "/probe", container) == 200
    assert seen[-1] == {
        "user": "unset",
        "user_id": None,
        "mfa_gate": "unset",
        "mfa_check": False,
        "profile_gate": "refused",
    }
    assert redis.commands == [("get", key)]
    assert redis.fake.ttl(key) <= AGED_TTL
    assert redis.fake.get(key) == before

    # The account list and the account switch are reached, and do not renew.
    for method, path in EXEMPT:
        redis.commands.clear()
        assert await _send(app, method, path, container) == 200
        assert seen[-1]["user"] == account and seen[-1]["profile_gate"] == "unset"
        assert redis.commands == [("get", key)]
    assert redis.fake.ttl(key) <= AGED_TTL
    assert redis.fake.get(key) == before

    # The account's session of the other profile: its row there is active.
    assert await _send(app, "GET", "/api/v1/auth/accounts", elsewhere, SECOND_HOST) == 200
    assert seen[-1]["user"] == account and seen[-1]["profile_gate"] == "unset"
    assert redis.fake.ttl(f"session:{elsewhere}") > AGED_TTL

    # The other account of the session was never touched: once it is the active
    # one, the session is admitted again. (Switched by the store: the route that
    # switches decides for its target in another change.)
    assert manager.switch_account(container, other, expected_profile="default")
    assert await _send(app, "GET", "/probe", container) == 200
    assert seen[-1]["user"] == other and seen[-1]["profile_gate"] == "unset"
