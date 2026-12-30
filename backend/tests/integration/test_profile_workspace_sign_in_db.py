"""The workspace of a host profile after a sign-in or sign-up there, on PostgreSQL (#3400).

The real routes, session store and allocation; the harness is the one of
``test_sign_in_route_pins_db.py`` and the vector collection call is recorded as
in ``test_profile_workspace_db.py``.

- one sign-in leaves one workspace of the profile, a second one creates nothing;
- a preparation that does not finish keeps the sign-in and is tried again;
- the account's current workspace of the default profile is never touched.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from structlog.testing import capture_logs

from api.routes import auth as auth_routes
from auth.dependencies import require_session_auth
from auth.host_profile_access import host_profile_access
from config.settings import get_settings
from models.auth import Workspace
from services import profile_workspace
from services.profile_workspace import ProfileWorkspaceStatus
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST
from tests.auth._host_profiles import use_access, use_profiles
from tests.integration import test_sign_in_route_pins_db as pins
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_email_signup_host_profile_db import _read_from, _second_request
from tests.integration.test_email_signup_statement_pins_db import (
    account_of,
    address,
    ask,
    finish_through_route,
    route_store,
    session_id_of,
    token_of,
)
from tests.integration.test_sign_in_route_pins_db import (  # noqa: F401
    World,
    env,
    maker,
    someone,
    world,
)
from utils.exceptions import SignupSessionUnavailableError

from .test_profile_session_workspace_db import _ask
from .test_profile_workspace_db import (
    ONE_OF_EACH,
    SECOND,
    Maker,
    _build,
    _current,
    _remove_account,
    _rows,
    collections,  # noqa: F401 - autouse
    profiles,  # noqa: F401 - autouse
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

REAL = auth_routes._prepare_profile_workspace
ROOT = "https://second.example.org/"
SIGNED_IN = [("sign_in_succeeded", "password", None, True)]

# A sign-in of an account whose workspace of the profile is ready.
READY_SIGN_IN_STATEMENTS = [
    "SELECT users",
    "SELECT users",
    "SELECT users FOR SHARE",
    "SELECT users",
    "UPDATE users",
    # The helper: the workspace, its context and the search settings are read.
    "SELECT workspaces",
    "SELECT contexts",
    "SELECT context_search_configs",
    # The note of the browser, as after any sign-in.
    "SET",
    "SELECT users FOR NO KEY UPDATE",
    "INSERT user_known_devices",
    "DELETE user_known_devices",
]
READY_SIGN_IN_COMMANDS = [
    ("get", "login_attempts:user:<owner>"),
    ("setex", "session:<new sid>"),
    ("sadd", "user_sessions:<owner>"),
    ("expire", "user_sessions:<owner>"),
    ("set", "signin_sweep_lock:<owner>"),
    ("get", "session:<new sid>"),
    ("watch", "signin_sweep_lock:<owner>"),
    ("get", "signin_sweep_lock:<owner>"),
    ("multi", ""),
    ("set", "signin_sweep_fence:<owner>"),
    ("smembers", "user_sessions:<owner>"),
    ("set", "session_index:since"),
    ("get", "session_index:since"),
    ("scan", "0"),
    ("get", "session:<new sid>"),
    ("watch", "signin_sweep_fence:<owner>"),
    ("get", "signin_sweep_fence:<owner>"),
    ("multi", ""),
    ("delete", "session:<new sid>"),
    ("srem", "user_sessions:<owner>"),
    ("get", "session:<new sid>"),
    ("watch", "signin_sweep_lock:<owner>"),
    ("get", "signin_sweep_lock:<owner>"),
    ("multi", ""),
    ("delete", "signin_sweep_lock:<owner>"),
    ("delete", "login_attempts:user:<owner>"),
]


@pytest.fixture(autouse=True)
def on_the_profile(monkeypatch) -> None:
    """The requests of the harness arrive on the host of the profile."""
    use_access(monkeypatch, default="allow")
    monkeypatch.setattr(pins, "DEFAULT_HOST", SECOND_HOST)


@pytest_asyncio.fixture(loop_scope="session")
async def account(world) -> AsyncIterator[Any]:
    """An account with a password and a current workspace of the default profile."""
    created = await world.account("owner", password_hash=pins.PASSWORD_HASH)
    await _build(world.maker, created.user_id, host_profile_id=None, current=True)
    yield created
    await _remove_account(world.maker, created.user_id)


async def _sign_in(world: World, account: Any) -> None:
    """A completed sign-in: the answer, the cookie, one record."""
    await world.password(account.email)
    seen = world.seen[-1]
    status, body = seen.answer
    assert (status, json.loads(body)["redirect_url"]) == (200, ROOT)
    assert seen.session_cookie is True
    assert seen.records == SIGNED_IN
    assert world.manager.get_session(world.sid, expected_profile="second") is not None


async def _standard(maker: Maker, uid: str) -> int:
    async with maker() as db:
        return int(
            await db.scalar(
                select(func.count())
                .select_from(Workspace)
                .where(Workspace.owner_user_id == uid, Workspace.host_profile_id.is_(None))
            )
            or 0
        )


async def _session_workspace(world: World, uid: str) -> UUID | None:
    """What the session dependency answers for a session of the profile."""
    user = await _ask(require_session_auth, world.maker, uid, SECOND_HOST)
    return user["current_workspace_id"]


def _prepared(lines: list[Any]) -> list[Any]:
    """The lines of the helper."""
    return [line for line in lines if line["event"].startswith("profile_workspace_prepare")]


async def test_a_sign_in_prepares_one_workspace_of_the_profile(world, account, collections) -> None:
    before = await _current(world.maker, account.user_id)

    await _sign_in(world, account)

    rows = await _rows(world.maker, account.user_id)
    assert rows.counts() == ONE_OF_EACH
    assert rows.members == [(account.user_id, "owner")]
    assert len(collections) == 1
    assert await _standard(world.maker, account.user_id) == 1  # the one it had
    assert before is not None
    assert await _current(world.maker, account.user_id) == before
    # The session gets the workspace of the profile, not that one.
    assert await _session_workspace(world, account.user_id) == rows.live[0]


async def test_a_second_sign_in_creates_nothing(monkeypatch, world, account, async_engine) -> None:
    helper: list[str] = []

    async def _recorded(user_id: str, *, host_profile: str) -> None:
        with StatementRecorder(async_engine) as recorder:
            await REAL(user_id, host_profile=host_profile)
        helper[:] = recorder.statements

    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", _recorded)
    await _sign_in(world, account)
    first = await _rows(world.maker, account.user_id)
    assert [sql for sql in helper if sql.startswith("INSERT INTO workspaces ")]

    await _sign_in(world, account)

    assert await _rows(world.maker, account.user_id) == first
    assert helper
    assert not [sql for sql in helper if not sql.startswith("SELECT ")]
    second = world.seen[-1]
    assert second.sql == READY_SIGN_IN_STATEMENTS, second.sql
    assert second.redis == READY_SIGN_IN_COMMANDS, second.redis

    # The helper adds no Redis command.
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", AsyncMock())
    await _sign_in(world, account)
    assert world.seen[-1].redis == READY_SIGN_IN_COMMANDS


async def test_a_failed_collection_keeps_the_sign_in_and_is_finished_next_time(
    monkeypatch, world, account, collections
) -> None:
    with monkeypatch.context() as patched:
        patched.setattr(
            profile_workspace,
            "ensure_kagura_memories_collection",
            AsyncMock(side_effect=RuntimeError("down")),
        )
        await _sign_in(world, account)
    prepared = await _rows(world.maker, account.user_id)
    assert prepared.counts() == ONE_OF_EACH
    assert collections == []

    await _sign_in(world, account)

    assert len(collections) == 1
    assert await _rows(world.maker, account.user_id) == prepared
    assert await _session_workspace(world, account.user_id) == prepared.live[0]


@pytest.mark.parametrize(
    ("step", "replacement", "counts"),
    [
        (
            "ensure_kagura_memories_collection",
            AsyncMock(side_effect=RuntimeError("down")),
            ONE_OF_EACH,
        ),
        (
            "_initial_context",
            AsyncMock(return_value=ProfileWorkspaceStatus.BUSY),
            (1, 0, 1, 0, 0),
        ),
    ],
    ids=["collection", "context"],
)
async def test_an_unfinished_preparation_already_answers_the_workspace(
    monkeypatch, world, account, step, replacement, counts
) -> None:
    monkeypatch.setattr(profile_workspace, step, replacement)

    with capture_logs() as lines:
        await _sign_in(world, account)

    rows = await _rows(world.maker, account.user_id)
    assert rows.counts() == counts
    assert await _session_workspace(world, account.user_id) == rows.live[0]
    assert _prepared(lines) == [
        {
            "event": "profile_workspace_prepared",
            "log_level": "warning",
            "status": "incomplete",
            "workspace_id": str(rows.live[0]),
        }
    ]


async def test_a_busy_owner_lock_leaves_no_workspace(monkeypatch, world, account) -> None:
    async def _busy(_db: Any, _owner: str, *, wait: bool) -> bool:
        return False

    with monkeypatch.context() as patched:
        patched.setattr(profile_workspace, "owner_slot_lock", _busy)
        with capture_logs() as lines:
            await _sign_in(world, account)
    assert (await _rows(world.maker, account.user_id)).counts() == (0, 0, 0, 0, 0)
    assert await _session_workspace(world, account.user_id) is None
    assert [(line["status"], line["workspace_id"]) for line in _prepared(lines)] == [("busy", None)]

    await _sign_in(world, account)

    assert (await _rows(world.maker, account.user_id)).counts() == ONE_OF_EACH


async def test_a_deleted_profile_workspace_is_not_created_again(world, account) -> None:
    await _sign_in(world, account)
    (workspace_id,) = (await _rows(world.maker, account.user_id)).live
    async with world.maker() as db:
        await db.execute(
            update(Workspace).where(Workspace.id == workspace_id).values(deleted_at=func.now())
        )
        await db.commit()

    await _sign_in(world, account)

    rows = await _rows(world.maker, account.user_id)
    assert (rows.live, rows.ended) == ([], [workspace_id])
    assert await _session_workspace(world, account.user_id) is None


async def test_the_default_host_prepares_none_while_a_profile_is_enabled(
    monkeypatch, world, collections
) -> None:
    monkeypatch.setattr(pins, "DEFAULT_HOST", DEFAULT_HOST)
    account = await world.account("owner", password_hash=pins.PASSWORD_HASH)
    try:
        await world.password(account.email)

        assert world.seen[-1].answer[0] == 200
        assert (await _rows(world.maker, account.user_id)).counts() == (0, 0, 0, 0, 0)
        assert collections == []
        assert await _standard(world.maker, account.user_id) == 1
        assert await _current(world.maker, account.user_id) is not None
    finally:
        await _remove_account(world.maker, account.user_id)


# --- after an e-mail sign-up ---


@pytest.fixture
def sign_up(monkeypatch, world) -> Any:
    """The profile offers sign-up; the real decision; the session store of the route."""
    use_profiles(monkeypatch, replace(SECOND, self_signup=True))
    monkeypatch.setattr(get_settings(), "allow_registration", True)
    monkeypatch.setattr("auth.session_grant.host_profile_access", host_profile_access)
    manager, _recorder = route_store(monkeypatch)
    _read_from(monkeypatch, world.maker)
    return manager


async def test_a_sign_up_on_a_profile_prepares_its_workspace(
    world, sign_up, db_session, sign_in_sink, collections
) -> None:
    email = address()
    token = token_of(await ask(world.maker, email, host_profile="second"))

    response = await finish_through_route(world.maker, token, _second_request(), terms=None)

    user = await account_of(db_session, email)
    assert user is not None
    user_id = user.user_id
    await db_session.rollback()
    try:
        assert (response.status_code, json.loads(response.body)) == (200, {"redirect_url": ROOT})
        session = sign_up.get_session(session_id_of(response), expected_profile="second")
        assert session is not None and session["user_id"] == user_id
        rows = await _rows(world.maker, user_id)
        assert rows.counts() == ONE_OF_EACH
        assert await _standard(world.maker, user_id) == 0
        assert len(collections) == 1
        assert await _current(world.maker, user_id) is None
        assert await _session_workspace(world, user_id) == rows.live[0]
        assert [(row.action, row.user_id) for row in sign_in_sink.rows] == [
            ("sign_in_succeeded", user_id)
        ]
    finally:
        await _remove_account(world.maker, user_id)


async def test_a_sign_up_without_a_session_prepares_nothing(
    monkeypatch, world, sign_up, db_session, collections
) -> None:
    email = address()
    token = token_of(await ask(world.maker, email, host_profile="second"))
    # The two decisions for the new account, then the one of the session write.
    access = use_access(monkeypatch, {(None, "second"): "allow"}, default="refuse")

    with pytest.raises(SignupSessionUnavailableError):
        await finish_through_route(world.maker, token, _second_request(), terms=None)

    user = await account_of(db_session, email)
    assert user is not None
    user_id = user.user_id
    await db_session.rollback()
    try:
        assert access.calls == [(None, "second"), (None, "second"), (user_id, "second")]
        assert (await _rows(world.maker, user_id)).counts() == (0, 0, 0, 0, 0)
        assert await _standard(world.maker, user_id) == 0
        assert collections == []
    finally:
        await _remove_account(world.maker, user_id)
