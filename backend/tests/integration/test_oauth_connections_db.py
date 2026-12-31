"""The connections of an account on an additional host profile, on PostgreSQL (#3414).

First the list as the service reads it, then the two routes through the
application, and last what the end of a connection does beside a refresh and on
a filled table.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.profile_oauth_connections import end_oauth_connection
from models.auth import (
    Context,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2Token,
    User,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
)
from models.memory_source import MemorySource
from services import credential_default_context
from services.memory_source import ClientSource
from services.oauth_connections import ConnectionPage, ConnectionSummary, list_connections
from services.oauth_grant_revocation import grant_end_statements
from tests.api._profile_connection_routes import CONNECTIONS, serve_connection_routes
from tests.api._profile_requests import profile_request
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth._oauth_server_layer import USER_ID, OAuthRows, client_id_of
from tests.integration._oauth_profile_pins import World
from tests.integration._sign_in_pins import shapes
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_oauth_google_connected_apps_db import _wait_for_lock_waiters
from tests.integration.test_oauth_profile_authorize_db import ACCESS, Second, second, world
from tests.integration.test_oauth_unknown_row_pins_db import pg_rows
from tests.services.test_credential_default_context_db import (
    _client,
    _code,
    _seed,
    _token,
    _written_by,
)
from utils.exceptions import CursorInvalidError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["pg_rows", "second", "world"]

_EXPIRED = {"age_minutes": 120}


# --- the list -----------------------------------------------------------------------------------


def _user() -> str:
    return f"u-{uuid4().hex[:8]}"


def _row(
    client_id: str,
    user: str,
    grant_id: UUID | None,
    scope: str = "memory:read",
    *,
    profile: str | None = "second",
    **over: Any,
) -> OAuth2Token:
    row = _token(client_id, user, scope, **over)
    row.host_profile = profile
    row.grant_id = grant_id
    return row


def _rotated(client_id: str, user: str, grant_id: UUID, scope: str, age_minutes: int) -> Any:
    return _row(
        client_id,
        user,
        grant_id,
        scope,
        age_minutes=age_minutes,
        refresh=True,
        access_revoked=True,
        refresh_revoked=True,
    )


async def _list(db: AsyncSession, user: str, **over: Any) -> ConnectionPage:
    asked: dict[str, Any] = {"host_profile": "second", "workspace_id": None, "limit": 50, **over}
    return await list_connections(db, user_id=user, **asked)


async def _ids(db: AsyncSession, user: str, **over: Any) -> list[UUID]:
    return [item.grant_id for item in (await _list(db, user, **over)).connections]


async def test_a_connection_is_one_item_with_its_first_and_last_time(db_session) -> None:
    user, client_id, grant_id = _user(), await _client(db_session, "Example Connector"), uuid4()
    first = _rotated(client_id, user, grant_id, "memory:admin", 90)
    live = _row(client_id, user, grant_id, "memory:write memory:read", age_minutes=5, refresh=True)
    db_session.add_all([first, _rotated(client_id, user, grant_id, "memory:admin", 45), live])
    await db_session.flush()

    page = await _list(db_session, user)

    assert page == ConnectionPage(
        [
            ConnectionSummary(
                grant_id=grant_id,
                client_name="Example Connector",
                scopes=["memory:read", "memory:write"],
                first_issued_at=first.issued_at,
                last_issued_at=live.issued_at,
                sources=[],
                sources_available=True,
            )
        ],
        None,
    )


@pytest.mark.parametrize(
    ("columns", "listed"),
    [
        pytest.param({}, True, id="access-token-alone"),
        pytest.param({**_EXPIRED, "refresh": True}, True, id="refresh-token"),
        # A revocation of the access token leaves the connection (RFC 7009).
        pytest.param({"refresh": True, "access_revoked": True}, True, id="access-token-revoked"),
        pytest.param(_EXPIRED, False, id="expired-without-refresh"),
        pytest.param(
            {"refresh": True, "access_revoked": True, "refresh_revoked": True}, False, id="rotated"
        ),
        pytest.param(
            {
                "refresh": True,
                "access_revoked": True,
                "refresh_revoked": True,
                "revoked": True,
            },
            False,
            id="ended",
        ),
        pytest.param({"refresh": True, "revoked": True}, False, id="revoked-without-stamps"),
        pytest.param({"profile": None}, False, id="default-profile"),
        pytest.param({"profile": "third"}, False, id="another-profile"),
        pytest.param({"grant_id": None}, False, id="no-grant-id"),
        pytest.param({"user": "someone-else"}, False, id="another-account"),
    ],
)
async def test_which_connections_are_listed(db_session, columns, listed) -> None:
    user, client_id = _user(), await _client(db_session)
    seed = {"grant_id": uuid4(), "user": user, **columns}
    db_session.add(_row(client_id, seed.pop("user"), seed.pop("grant_id"), **seed))
    await db_session.flush()
    assert len(await _ids(db_session, user)) == listed


async def test_a_pending_code_is_no_connection_yet(db_session) -> None:
    user, client_id = _user(), await _client(db_session)
    code = _code(client_id, user)
    code.host_profile, code.grant_id = "second", uuid4()
    db_session.add(code)
    await db_session.flush()
    assert await _ids(db_session, user) == []


async def test_a_client_that_belongs_to_another_profile_by_now(db_session) -> None:
    user, grant_id = _user(), uuid4()
    client_id = await _client(db_session, host_profile="third")
    db_session.add(_row(client_id, user, grant_id))
    await db_session.flush()
    assert await _ids(db_session, user) == [grant_id]
    assert await _ids(db_session, user, host_profile="third") == []


async def test_the_pages_follow_the_last_issue_then_the_id(db_session) -> None:
    user, client_id = _user(), await _client(db_session)
    at = datetime(2026, 10, 20, 9, 0, 0, 123456)
    # Three with one time, one newer by a microsecond, one older.
    grants = sorted((uuid4() for _ in range(5)), reverse=True)
    times = [at, at, at, at + timedelta(microseconds=1), at - timedelta(minutes=1)]
    for grant_id, issued_at in zip(grants, times, strict=True):
        row = _row(client_id, user, grant_id, refresh=True)
        row.issued_at = issued_at
        db_session.add(row)
    await db_session.flush()
    expected = [grants[3], *grants[:3], grants[4]]
    assert await _ids(db_session, user) == expected

    for limit in (1, 2, 3, 5):
        seen: list[UUID] = []
        cursor = None
        for _ in range(6):
            page = await _list(db_session, user, limit=limit, cursor=cursor)
            seen += [item.grant_id for item in page.connections]
            cursor = page.next_cursor
            if cursor is None:
                break
            assert len(page.connections) == limit
        assert (seen, cursor) == (expected, None), limit


async def test_a_refresh_between_two_pages_moves_a_connection_to_the_front(db_session) -> None:
    user, client_id = _user(), await _client(db_session)
    newer, older = uuid4(), uuid4()
    db_session.add_all(
        [
            _row(client_id, user, newer, age_minutes=1),
            _rotated(client_id, user, older, "memory:read", 9),
            _row(client_id, user, older, age_minutes=5),
        ]
    )
    await db_session.flush()
    page = await _list(db_session, user, limit=1)
    db_session.add(_row(client_id, user, older))
    await db_session.flush()

    # Also not on it with the older rows it still has.
    assert await _ids(db_session, user, limit=1, cursor=page.next_cursor) == []
    assert await _ids(db_session, user) == [older, newer]


@pytest.mark.parametrize("cursor", ["", "garbage", "bnVsbA=="])
async def test_a_cursor_that_is_not_ours(db_session, cursor) -> None:
    with pytest.raises(CursorInvalidError):
        await _list(db_session, _user(), cursor=cursor)


@pytest.mark.parametrize("host_profile", ["default", ""])
async def test_the_default_profile_has_no_such_list(host_profile) -> None:
    db = AsyncMock()
    with pytest.raises(ValueError, match="host profile"):
        await _list(db, "u", host_profile=host_profile)
    assert db.mock_calls == []


async def test_the_sources_are_those_of_the_given_workspace(db_session) -> None:
    user = _user()
    ws_a, ws_b, ctx = await _seed(db_session, user)
    client_id = await _client(db_session)
    refs = {
        ws.id: await _written_by(db_session, user, client_id, context)
        for ws, context in ((ws_a, ctx["a1"]), (ws_b, ctx["b1"]))
    }
    db_session.add_all([_row(client_id, user, uuid4()) for _ in range(2)])
    await db_session.flush()

    for workspace_id, ref in refs.items():
        page = await _list(db_session, user, workspace_id=workspace_id)
        # A source belongs to the client: both connections have it.
        assert [item.sources for item in page.connections] == [
            [ClientSource(workspace_id=workspace_id, source_ref=ref)]
        ] * 2
    for workspace_id in (None, uuid4()):
        page = await _list(db_session, user, workspace_id=workspace_id)
        assert [(item.sources, item.sources_available) for item in page.connections] == [
            ([], True)
        ] * 2


async def test_a_failed_read_of_the_sources_keeps_the_list(db_session) -> None:
    user, client_id, grant_id = _user(), await _client(db_session), uuid4()
    db_session.add(_row(client_id, user, grant_id))
    await db_session.flush()

    async def fail(db: AsyncSession, **_kwargs: Any) -> None:
        await db.execute(text("SELECT 1 / 0"))

    with patch.object(
        credential_default_context, "own_oauth_client_sources", new=AsyncMock(side_effect=fail)
    ):
        (item,) = (await _list(db_session, user, workspace_id=uuid4())).connections
    assert (item.grant_id, item.sources, item.sources_available) == (grant_id, [], False)
    assert (item.client_name, item.scopes) == ("Desktop App", ["memory:read"])
    # The transaction is still usable.
    assert await _ids(db_session, user) == [grant_id]


async def test_the_statements_do_not_grow_with_the_connections(db_session) -> None:
    user = _user()
    ws_a, _ws_b, ctx = await _seed(db_session, user)

    async def ran(count: int, **over: Any) -> list[str]:
        with StatementRecorder(db_session.bind) as recorder:
            assert len(await _ids(db_session, user, workspace_id=ws_a.id, **over)) == count
        return shapes(recorder.statements)

    assert await ran(0) == ["SELECT oauth_tokens"]
    with_sources = [
        "SELECT oauth_tokens",
        "SAVEPOINT",
        "SELECT workspace_members",
        "SELECT memory_sources",
        "RELEASE SAVEPOINT",
    ]
    for total in (1, 10):
        while len(await _ids(db_session, user)) < total:
            client_id = await _client(db_session)
            await _written_by(db_session, user, client_id, ctx["a1"])
            db_session.add(_row(client_id, user, uuid4()))
            await db_session.flush()
        assert await ran(total) == with_sources


# --- the routes ---------------------------------------------------------------------------------

_END = ["SELECT users FOR UPDATE", "DELETE oauth_authorization_codes", "UPDATE oauth_tokens"]
_STAMPS = {"revoked", "access_token_revoked_at", "refresh_token_revoked_at"}


@pytest_asyncio.fixture(loop_scope="session")
async def served(second: Second, monkeypatch) -> AsyncIterator[Second]:  # noqa: F811
    serve_connection_routes(monkeypatch)
    yield second


async def _connect(second: Second) -> str:  # noqa: F811
    """One approval of the client ``web`` and its exchange; the refresh token."""
    issued = await second.exchange(second.web, await second.code(second.web))
    assert issued["status"] == 200, issued
    return issued["refresh_token"]


async def _renewed(second: Second, token: str) -> str:  # noqa: F811
    answer = await second.refresh(second.web, token)
    assert answer["status"] == 200, answer
    return answer["refresh_token"]


async def _connections(second: Second) -> list[dict[str, Any]]:  # noqa: F811
    answer = await second.world.request("GET", CONNECTIONS, headers=second.cookie)
    assert answer.status_code == 200, answer.text
    assert answer.json()["next_cursor"] is None
    return answer.json()["connections"]


async def _end(second: Second, grant_id: Any) -> Any:  # noqa: F811
    return await second.world.request("DELETE", f"{CONNECTIONS}/{grant_id}", headers=second.cookie)


async def _columns(second: Second) -> list[dict[str, Any]]:  # noqa: F811
    """Every column of the token rows of ``web``, in the order of issue."""
    return [
        {attr.key: getattr(row, attr.key) for attr in OAuth2Token.__mapper__.column_attrs}
        for row in await second.rows(OAuth2Token, second.web)
    ]


async def test_two_approvals_of_one_client(served: Second) -> None:
    first = await _connect(served)
    (only,) = await _connections(served)
    other = await _connect(served)
    newer, older = await _connections(served)
    assert older == only and newer["grant_id"] != only["grant_id"]
    assert set(only) == {
        "grant_id",
        "client_name",
        "scopes",
        "first_issued_at",
        "last_issued_at",
        "sources",
        "sources_available",
    }
    assert (only["client_name"], only["scopes"]) == (
        "OAuth client",
        ["memory:read", "memory:write"],
    )
    assert only["first_issued_at"] == only["last_issued_at"]
    assert only["first_issued_at"].endswith("Z")
    assert (only["sources"], only["sources_available"]) == ([], True)

    # After two refreshes: the same connection, moved to the front.
    first = await _renewed(served, await _renewed(served, first))
    moved, second_item = await _connections(served)
    assert second_item == newer
    assert (moved["grant_id"], moved["first_issued_at"]) == (
        only["grant_id"],
        only["first_issued_at"],
    )
    assert moved["last_issued_at"] > only["last_issued_at"]

    before = await _columns(served)
    ended = await _end(served, moved["grant_id"])
    assert (ended.status_code, ended.content) == (204, b"")
    assert await _connections(served) == [newer]
    refused = await served.refresh(served.web, first)
    assert (refused["status"], refused["error"]) == (400, "invalid_grant")
    await _renewed(served, other)

    # The rows stay. Only the usable one of the connection was changed.
    after = (await _columns(served))[: len(before)]
    changed = [
        {key for key, value in row.items() if value != old[key]}
        for old, row in zip(before, after, strict=True)
    ]
    # In the order of issue: the exchange, the other connection (rotated by the
    # refresh above), the first refresh, the second refresh.
    assert changed == [set(), _STAMPS - {"revoked"}, set(), _STAMPS]


async def test_what_the_routes_run(served: Second) -> None:
    world, user_id = served.world, served.world.user_id  # noqa: F811

    async def ran(method: str, path: str) -> tuple[int, list[str]]:
        recorded = await world.record(method, path, headers=served.cookie)
        # The session is read and renewed by the middleware; the routes run no command.
        assert recorded.redis == []
        return recorded.status, recorded.statements

    session = [ACCESS, "SELECT workspaces"]
    assert await ran("GET", CONNECTIONS) == (200, [*session, "SELECT oauth_tokens"])
    await _connect(served)
    (item,) = await _connections(served)
    assert await ran("GET", CONNECTIONS) == (200, [*session, "SELECT oauth_tokens"])

    async with _ProfileWorkspace(world, user_id, served.web) as (workspace_id, ref):
        assert await ran("GET", CONNECTIONS) == (
            200,
            [
                *session,
                "SELECT oauth_tokens",
                "SAVEPOINT",
                "SELECT workspace_members",
                "SELECT memory_sources",
                "RELEASE SAVEPOINT",
            ],
        )
        (with_source,) = await _connections(served)
        assert with_source == {
            **item,
            "sources": [{"workspace_id": str(workspace_id), "source_ref": ref}],
        }

    one = f"{CONNECTIONS}/{item['grant_id']}"
    assert await ran("DELETE", one) == (204, [*session, *_END])
    assert await ran("DELETE", one) == (404, [*session, *_END])


class _ProfileWorkspace:
    """The account's workspace on ``second`` and one on the default profile.

    The client wrote a memory in each; the reference of the first is returned.
    """

    def __init__(self, world: World, user_id: str, client_id: str) -> None:  # noqa: F811
        self._world, self._user_id, self._client_id = world, user_id, client_id
        self._ids = (uuid4(), uuid4())

    async def __aenter__(self) -> tuple[UUID, str]:
        refs = []
        async with self._world.maker() as db:
            for workspace_id, profile in zip(self._ids, ("second", None), strict=True):
                db.add(
                    Workspace(
                        id=workspace_id,
                        name=f"w-{workspace_id.hex[:6]}",
                        owner_user_id=self._user_id,
                        host_profile_id=profile,
                    )
                )
                await db.flush()
                context = Context(
                    id=uuid4(),
                    workspace_id=workspace_id,
                    name="notes",
                    display_name="notes",
                    created_by=self._user_id,
                )
                db.add_all(
                    [
                        WorkspaceMember(
                            workspace_id=workspace_id,
                            user_id=self._user_id,
                            role=WorkspaceRole.OWNER,
                        ),
                        context,
                    ]
                )
                await db.flush()
                refs.append(await _written_by(db, self._user_id, self._client_id, context))
            await db.commit()
        return self._ids[0], refs[0]

    async def __aexit__(self, *_exc: Any) -> None:
        async with self._world.maker() as db:
            await db.execute(delete(MemorySource).where(MemorySource.workspace_id.in_(self._ids)))
            await db.execute(delete(Workspace).where(Workspace.id.in_(self._ids)))
            await db.commit()


async def test_an_id_that_names_no_connection_of_the_caller(served: Second) -> None:
    """Unknown, of another account, of another profile, ended: one answer, no row changed."""
    await _connect(served)
    (own,) = await _connections(served)
    others: dict[str, UUID] = {"account": uuid4(), "profile": uuid4(), "default": uuid4()}
    async with served.world.maker() as db:
        for name, grant_id in others.items():
            user = "someone-else" if name == "account" else served.world.user_id
            profile = {"profile": "third", "default": None}.get(name, "second")
            db.add(_row(served.web, user, grant_id, profile=profile, refresh=True))
        await db.commit()
    before = await _columns(served)
    assert len(before) == 4

    answers = [await _end(served, grant_id) for grant_id in (uuid4(), *others.values())]
    assert await _columns(served) == before
    assert (await _end(served, own["grant_id"])).status_code == 204
    ended = await _columns(served)
    answers.append(await _end(served, own["grant_id"]))
    assert await _columns(served) == ended

    assert [answer.status_code for answer in answers] == [404] * 5
    assert {answer.content for answer in answers} == {answers[0].content}
    assert answers[0].json()["message"] == "OAuth connection not found"


async def test_what_is_not_listed_can_still_be_ended(served: Second) -> None:
    """A connection that expired, and one of a client that moved to another profile."""
    expired, moved = uuid4(), uuid4()
    async with served.world.maker() as db:
        db.add(_row(served.web, served.world.user_id, expired, **_EXPIRED))
        db.add(_row(served.secret, served.world.user_id, moved, refresh=True))
        await db.execute(
            update(OAuth2Client)
            .where(OAuth2Client.client_id == served.secret)
            .values(host_profile="third")
        )
        await db.commit()
    assert [item["grant_id"] for item in await _connections(served)] == [str(moved)]
    for grant_id in (expired, moved):
        statuses = [(await _end(served, grant_id)).status_code for _ in range(2)]
        assert statuses == [204, 404]
    assert await _connections(served) == []


async def test_a_pending_code_goes_with_its_connection(served: Second) -> None:
    await _connect(served)
    (item,) = await _connections(served)
    async with served.world.maker() as db:
        for grant_id in (UUID(item["grant_id"]), uuid4()):
            code = _code(served.web, served.world.user_id)
            code.host_profile, code.grant_id = "second", grant_id
            db.add(code)
        await db.commit()
    assert (await _end(served, item["grant_id"])).status_code == 204
    left = await served.rows(OAuth2AuthorizationCode, served.web)
    assert [row.grant_id == UUID(item["grant_id"]) for row in left] == [False]


async def test_the_pages_through_the_route(served: Second) -> None:
    grants = [uuid4() for _ in range(3)]
    async with served.world.maker() as db:
        for age, grant_id in enumerate(grants, start=1):
            db.add(_row(served.web, served.world.user_id, grant_id, age_minutes=age))
        await db.commit()
    seen, params = [], {"limit": "2"}
    for _ in range(2):
        answer = await served.world.request(
            "GET", CONNECTIONS, headers=served.cookie, params=params
        )
        page = answer.json()
        seen += [item["grant_id"] for item in page["connections"]]
        params["cursor"] = page["next_cursor"]
    assert (seen, page["next_cursor"]) == ([str(grant_id) for grant_id in grants], None)


# --- beside a refresh, and on a filled table ------------------------------------------------------


async def test_the_end_of_a_connection_waits_for_a_refresh(
    async_engine: Any,
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held token row queues both: the refresh first, then the end of the connection.

    The refresh holds the owner's row and waits for its token; the end waits for
    the owner and then covers the token the refresh wrote.
    """
    use_profiles(monkeypatch, SECOND)
    grant = pg_rows.grant("second")
    assert grant.grant_id is not None
    request = profile_request(method="DELETE")

    async def end() -> None:
        async with async_sessionmaker(async_engine, class_=AsyncSession)() as db:
            await end_oauth_connection(grant.grant_id, {"user_id": USER_ID}, request, db)

    with pg_rows.factory() as holder:
        holder.execute(
            select(OAuth2Token.id).where(OAuth2Token.id == grant.live.id).with_for_update()
        )
        refresh = asyncio.create_task(
            asyncio.to_thread(pg_rows.refresh, "second", grant.live.value)
        )
        await asyncio.to_thread(_wait_for_lock_waiters, pg_rows, 1)
        ending = asyncio.create_task(end())
        await asyncio.to_thread(_wait_for_lock_waiters, pg_rows, 2)
        holder.commit()
    answer = await asyncio.wait_for(refresh, 30)
    await asyncio.wait_for(ending, 30)

    assert answer.status_code == 200, answer.body
    rows = pg_rows.all(OAuth2Token)
    assert len(rows) == 4
    assert [row.is_refresh_token_active() for row in rows] == [False] * 4
    assert rows[-1].revoked is True


async def test_the_revocation_finds_the_tokens_by_the_grant_id(
    pg_rows: OAuthRows,  # noqa: F811
) -> None:
    """The plan on a table that holds thousands of connections of one account."""
    grant = pg_rows.grant("second")
    with pg_rows.factory() as db:
        db.execute(
            text(
                "INSERT INTO oauth_tokens (client_id, user_id, token_type, access_token,"
                " refresh_token, scope, revoked, issued_at, expires_in, host_profile_id, grant_id)"
                " SELECT :client, :user, 'Bearer', md5('a' || n), md5('r' || n), 'memory:read', false,"
                " now(), 3600, 'second', gen_random_uuid() FROM generate_series(1, 5000) AS n"
            ),
            {"client": client_id_of("web", "second"), "user": USER_ID},
        )
        db.commit()
        db.execute(text("ANALYZE oauth_tokens"))
        db.commit()
        *_, revocation = grant_end_statements(
            USER_ID, host_profile="second", grant_id=grant.grant_id
        )
        sql = revocation.compile(
            dialect=pg_rows.engine.dialect, compile_kwargs={"literal_binds": True}
        )
        plan = "\n".join(db.connection().exec_driver_sql(f"EXPLAIN {sql}").scalars())
        db.rollback()
        assert db.scalar(select(User.user_id).where(User.user_id == USER_ID)) == USER_ID
    assert "ix_oauth_tokens_grant_id" in plan, plan
    assert "Seq Scan" not in plan, plan
