"""The two access-event readers against PostgreSQL (#3165).

``GET /api/v1/workspaces/{id}/access-events`` and ``GET /api/v1/admin/access-events``
through ``api.main.app`` with ``get_db`` on the test database. Each test seeds
its own workspaces (fresh ids) and reads them only, so it does not depend on
rows other tests left behind. ``memory_access_events`` is built by
``create_all`` here (no append-only trigger), which lets a test write the
shape of rows from earlier releases and remove its rows afterwards.

REQUIRE_TEST_DATABASE=1 makes a missing database fail rather than skip.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import app
from auth.dependencies import get_current_user_optional, require_session_auth
from config.settings import get_settings
from db.base import get_db
from models.auth import AuditLog, Context, IdentityLink, User, Workspace, WorkspaceMember
from models.memory import Memory
from models.memory_access_event import MemoryAccessEvent as Event
from services import memory_access_event_reader as reader
from services.audit_envelope import ENVELOPE_METADATA_KEYS
from services.audit_log_catalog import ACCESS_EVENTS_READ_ACTION, AUDIT_LOG_READ_ACTION
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

ADMIN_URL = "/api/v1/admin/access-events"
SYSTEM_ADMIN = {"user_id": "sysadmin-3165", "email": "sysadmin@example.test", "role": "admin"}
QUERY_HASH = "c0ffee" * 10 + "abcd"


def _ws_url(workspace_id: uuid.UUID) -> str:
    return f"/api/v1/workspaces/{workspace_id}/access-events"


@dataclass
class World:
    factory: async_sessionmaker[AsyncSession]
    client: httpx.AsyncClient
    as_user: dict[str, Any]
    users: list[str] = field(default_factory=list)
    workspaces: list[uuid.UUID] = field(default_factory=list)
    groups: list[uuid.UUID] = field(default_factory=list)

    def sign_in(self, user_id: str, *, admin: bool = False) -> None:
        self.as_user.clear()
        self.as_user.update(
            {
                "user_id": user_id,
                "email": f"{user_id}@example.test",
                "role": "admin" if admin else "user",
            }
        )

    async def user(self, prefix: str) -> str:
        user_id = f"{prefix}-{uuid.uuid4().hex[:12]}"
        async with self.factory() as db:
            db.add(User(user_id=user_id, email=f"{user_id}@example.test", name=f"Name {prefix}"))
            await db.commit()
        self.users.append(user_id)
        return user_id

    async def workspace(self, owner: str, members: dict[str, str]) -> uuid.UUID:
        workspace_id = uuid.uuid4()
        async with self.factory() as db:
            db.add(Workspace(id=workspace_id, name="AE", owner_user_id=owner, plan_name="promax"))
            await db.flush()
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=owner, role="owner"))
            for user_id, role in members.items():
                db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=role))
            await db.commit()
        self.workspaces.append(workspace_id)
        return workspace_id

    async def context(self, workspace_id: uuid.UUID, creator: str, *, private: bool) -> uuid.UUID:
        context_id = uuid.uuid4()
        async with self.factory() as db:
            db.add(
                Context(
                    id=context_id,
                    workspace_id=workspace_id,
                    name=f"c-{context_id.hex[:8]}",
                    created_by=creator,
                    is_private=private,
                )
            )
            await db.commit()
        return context_id

    async def memory(self, context_id: uuid.UUID) -> str:
        """A memory row in ``context_id`` (removed with its context)."""
        memory_id = uuid.uuid4()
        async with self.factory() as db:
            context = await db.get(Context, context_id)
            assert context is not None
            db.add(
                Memory(
                    id=memory_id,
                    user_id=context.created_by,
                    workspace_id=context.workspace_id,
                    context_id=context_id,
                    summary=f"m-{memory_id.hex[:6]}",
                    content="x",
                    type="note",
                    client="test",
                )
            )
            await db.commit()
        return str(memory_id)

    async def make_private(self, context_id: uuid.UUID) -> None:
        async with self.factory() as db:
            await db.execute(
                update(Context).where(Context.id == context_id).values(is_private=True)
            )
            await db.commit()

    async def link(self, *user_ids: str) -> None:
        group = uuid.uuid4()
        async with self.factory() as db:
            db.add_all([IdentityLink(group_id=group, user_id=u) for u in user_ids])
            await db.commit()
        self.groups.append(group)

    async def event(self, workspace_id: uuid.UUID, **values: Any) -> int:
        row = {
            "workspace_id": workspace_id,
            "user_id": "member-x",
            "principal_type": "session",
            "surface": "rest",
            "operation": "reference",
            "outcome": "success",
            "occurred_at": utcnow() - timedelta(minutes=5),
            **values,
        }
        async with self.factory() as db:
            event_id = await db.scalar(insert(Event).values(**row).returning(Event.id))
            await db.commit()
        assert event_id is not None
        return int(event_id)

    async def read_rows(self) -> list[AuditLog]:
        async with self.factory() as db:
            return list(
                (
                    await db.scalars(
                        select(AuditLog)
                        .where(
                            AuditLog.action == ACCESS_EVENTS_READ_ACTION,
                            AuditLog.user_id.in_([*self.users, SYSTEM_ADMIN["user_id"]]),
                        )
                        .order_by(AuditLog.id)
                    )
                ).all()
            )


@pytest.fixture
async def world(async_engine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def _db() -> AsyncIterator[AsyncSession]:
        async with maker() as db:
            yield db

    as_user: dict[str, Any] = dict(SYSTEM_ADMIN)

    async def _session_user() -> dict:
        return dict(as_user)

    monkeypatch.setattr(get_settings(), "system_admin_mode", "session")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_optional] = _session_user
    app.dependency_overrides[require_session_auth] = _session_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    state: World | None = None
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            state = World(factory=maker, client=client, as_user=as_user)
            yield state
    finally:
        app.dependency_overrides.clear()
        if state is not None:
            async with maker() as db:
                # An earlier migration test in the same run leaves the schema
                # alembic built, with the append-only trigger: lift it for the
                # cleanup only (a no-op on the create_all schema).
                await db.execute(text("ALTER TABLE memory_access_events DISABLE TRIGGER USER"))
                await db.execute(delete(Event).where(Event.workspace_id.in_(state.workspaces)))
                await db.execute(text("ALTER TABLE memory_access_events ENABLE TRIGGER USER"))
                await db.execute(
                    delete(AuditLog).where(
                        AuditLog.action.in_([ACCESS_EVENTS_READ_ACTION, AUDIT_LOG_READ_ACTION]),
                        AuditLog.user_id.in_([*state.users, SYSTEM_ADMIN["user_id"]]),
                    )
                )
                await db.execute(delete(Memory).where(Memory.workspace_id.in_(state.workspaces)))
                await db.execute(delete(Context).where(Context.workspace_id.in_(state.workspaces)))
                await db.execute(
                    delete(WorkspaceMember).where(
                        WorkspaceMember.workspace_id.in_(state.workspaces)
                    )
                )
                await db.execute(delete(Workspace).where(Workspace.id.in_(state.workspaces)))
                await db.execute(
                    delete(IdentityLink).where(IdentityLink.group_id.in_(state.groups))
                )
                await db.execute(delete(User).where(User.user_id.in_(state.users)))
                await db.commit()


def _ids(response: httpx.Response) -> set[int]:
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["items"]}


@dataclass
class Matrix:
    reader: str
    workspace: uuid.UUID
    other_workspace: uuid.UUID
    visible: dict[str, int]
    hidden: dict[str, int]


async def _matrix(w: World) -> Matrix:
    reader_id = await w.user("reader")
    linked = await w.user("linked")
    owner = await w.user("owner")
    peer = await w.user("peer")
    await w.link(reader_id, linked)
    workspace = await w.workspace(owner, {reader_id: "admin", peer: "admin", linked: "member"})
    other = await w.workspace(owner, {reader_id: "admin"})
    shared = await w.context(workspace, owner, private=False)
    own_private = await w.context(workspace, reader_id, private=True)
    linked_private = await w.context(workspace, linked, private=True)
    peer_private = await w.context(workspace, peer, private=True)
    moved = await w.context(other, owner, private=False)  # recorded in `workspace`
    elsewhere = await w.context(other, owner, private=False)
    gone = uuid.uuid4()  # a purged context: no row
    visible = {
        "shared": await w.event(workspace, context_id=shared, context_private=False),
        "shared legacy": await w.event(workspace, context_id=shared),
        "no context": await w.event(
            workspace,
            outcome="denied",
            policy_decision="rbac_denied",
            event_metadata={"requested_context_id": str(peer_private), "access": "read"},
        ),
        "own private": await w.event(workspace, context_id=own_private, context_private=True),
        "linked private": await w.event(workspace, context_id=linked_private, context_private=True),
        "purged shared": await w.event(workspace, context_id=gone, context_private=False),
    }
    hidden = {
        "peer private": await w.event(workspace, context_id=peer_private, context_private=True),
        "peer private legacy": await w.event(workspace, context_id=peer_private),
        "recorded private, now shared": await w.event(
            workspace, context_id=shared, context_private=True
        ),
        "purged private": await w.event(workspace, context_id=gone, context_private=True),
        "purged legacy": await w.event(workspace, context_id=gone),
        "moved away": await w.event(workspace, context_id=moved, context_private=False),
        "other workspace": await w.event(other, context_id=elsewhere, context_private=False),
    }
    return Matrix(reader_id, workspace, other, visible, hidden)


# --- visibility ------------------------------------------------------------------------


async def test_a_workspace_admin_sees_the_visible_rows_only(world: World) -> None:
    m = await _matrix(world)
    world.sign_in(m.reader)
    got = _ids(await world.client.get(_ws_url(m.workspace)))
    assert got == set(m.visible.values()), {
        name: event_id in got for name, event_id in {**m.visible, **m.hidden}.items()
    }


async def test_the_system_admin_sees_every_row(world: World) -> None:
    m = await _matrix(world)
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    both = set(m.visible.values()) | set(m.hidden.values())
    got = _ids(await world.client.get(ADMIN_URL, params={"workspace_id": str(m.workspace)}))
    assert got == both - {m.hidden["other workspace"]}
    got = _ids(await world.client.get(ADMIN_URL, params={"workspace_id": str(m.other_workspace)}))
    assert got == {m.hidden["other workspace"]}


async def test_the_context_filter_keeps_the_visibility_rule(world: World) -> None:
    m = await _matrix(world)
    world.sign_in(m.reader)
    async with world.factory() as db:
        peer_context = await db.scalar(
            select(Event.context_id).where(Event.id == m.hidden["peer private"])
        )
    response = await world.client.get(
        _ws_url(m.workspace), params={"context_id": str(peer_context)}
    )
    assert _ids(response) == set()


@pytest.mark.parametrize("role", ["member", "viewer"])
async def test_a_member_or_viewer_is_refused(world: World, role: str) -> None:
    owner = await world.user("owner")
    caller = await world.user(role)
    workspace = await world.workspace(owner, {caller: role})
    world.sign_in(caller)
    response = await world.client.get(_ws_url(workspace))
    assert response.status_code == 403
    assert await world.read_rows() == []


async def test_a_stranger_and_an_unknown_workspace_get_the_same_403(world: World) -> None:
    owner = await world.user("owner")
    stranger = await world.user("stranger")
    workspace = await world.workspace(owner, {})
    world.sign_in(stranger)
    known = await world.client.get(_ws_url(workspace))
    unknown = await world.client.get(_ws_url(uuid.uuid4()))
    assert known.status_code == unknown.status_code == 403
    assert known.json() == unknown.json()


async def test_an_api_key_is_refused_on_the_workspace_route(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    del app.dependency_overrides[require_session_auth]
    response = await world.client.get(
        _ws_url(workspace), headers={"Authorization": "Bearer kagura_not_a_real_key"}
    )
    assert response.status_code in (401, 403)
    assert "items" not in response.text


async def test_a_soft_deleted_workspace_is_404_here_and_read_by_the_admin(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    event_id = await world.event(workspace)
    async with world.factory() as db:
        await db.execute(
            update(Workspace).where(Workspace.id == workspace).values(deleted_at=utcnow())
        )
        await db.commit()
    world.sign_in(owner)
    assert (await world.client.get(_ws_url(workspace))).status_code == 404
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    got = _ids(await world.client.get(ADMIN_URL, params={"workspace_id": str(workspace)}))
    assert got == {event_id}


async def test_the_admin_route_refuses_a_non_admin(world: World) -> None:
    caller = await world.user("plain")
    world.sign_in(caller)
    assert (await world.client.get(ADMIN_URL)).status_code == 403


# --- fields ----------------------------------------------------------------------------


async def test_requested_ids_query_hash_and_unknown_keys(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    shared = await world.context(workspace, owner, private=False)
    memory = await world.memory(shared)
    named_context, legacy_context = (str(uuid.uuid4()) for _ in range(2))
    legacy = await world.event(
        workspace,
        operation="reference",
        outcome="denied",
        policy_decision="rbac_denied",
        principal_type="api_key",
        agent_id=uuid.uuid4(),
        event_metadata={
            "requested_context_id": legacy_context,
            "requested_memory_id": memory,
            "access": "read",
        },
    )
    context_deny = await world.event(
        workspace,
        outcome="denied",
        event_metadata={"requested_context_id": named_context, "access": "read"},
    )
    shadow = await world.event(
        workspace,
        operation="recall",
        policy_decision="would_deny",
        event_metadata={"filter_kind": "row", "memory_ids": [memory], "would_deny_count": 1},
    )
    recall = await world.event(
        workspace,
        operation="recall",
        context_id=shared,
        context_private=False,
        query_hash=QUERY_HASH,
        event_metadata={
            "content_memory_ids": [memory],
            "content_count": 1,
            "unknown_key": "kept out",
            "lane": {"nested": True},
        },
    )

    world.sign_in(owner)
    ws = await world.client.get(_ws_url(workspace))
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    admin = await world.client.get(ADMIN_URL, params={"workspace_id": str(workspace)})
    for response in (ws, admin):
        assert response.status_code == 200, response.text
        assert "query_hash" not in response.text
        assert QUERY_HASH not in response.text
        assert "kept out" not in response.text
        assert response.headers["cache-control"] == "no-store"
    ws_items = {item["id"]: item for item in ws.json()["items"]}
    admin_items = {item["id"]: item for item in admin.json()["items"]}

    # The workspace route: no requested id at all.
    assert "requested_" not in ws.text
    assert ws_items[legacy]["metadata"] == {"access": "read"}
    assert ws_items[context_deny]["metadata"] == {"access": "read"}
    # A row without a context answers no id list to a workspace reader.
    assert ws_items[shadow]["metadata"] == {"filter_kind": "row", "would_deny_count": 1}
    # The system admin: the memory id, never the legacy context id beside it.
    assert admin_items[legacy]["metadata"] == {"requested_memory_id": memory, "access": "read"}
    assert legacy_context not in admin.text
    assert admin_items[context_deny]["metadata"] == {
        "requested_context_id": named_context,
        "access": "read",
    }
    assert admin_items[shadow]["metadata"] == {
        "filter_kind": "row",
        "memory_ids": [memory],
        "would_deny_count": 1,
    }
    for items in (ws_items, admin_items):
        assert items[recall]["has_query"] is True
        assert items[legacy]["has_query"] is False
        assert items[recall]["metadata"] == {"content_memory_ids": [memory], "content_count": 1}
        assert items[recall]["occurred_at"].endswith("Z")


async def test_no_route_answers_the_session_link_and_both_show_the_erasure(
    world: World,
) -> None:
    """The export's rule (``ACCESS_EVENT_COLUMNS_LEFT_OUT``): no
    ``auth_session_ref``, ``session_id`` or ``run_id``. An erased subject's
    rows keep the marker account erasure writes."""
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    shared = await world.context(workspace, owner, private=False)
    ref = "ef" * 16
    linked = await world.event(
        workspace,
        context_id=shared,
        context_private=False,
        auth_session_ref=ref,
        session_id="client-session-token",
        run_id="client-run-token",
    )
    erased = await world.event(
        workspace,
        context_id=shared,
        context_private=False,
        user_id="erased:0123456789abcdef",
        event_metadata={"redacted": "erased_subject"},
    )
    erased_no_context = await world.event(
        workspace,
        outcome="denied",
        user_id="erased:0123456789abcdef",
        event_metadata={"redacted": "erased_subject"},
    )

    world.sign_in(owner)
    ws = await world.client.get(_ws_url(workspace))
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    admin = await world.client.get(ADMIN_URL, params={"workspace_id": str(workspace)})
    for response in (ws, admin):
        assert response.status_code == 200, response.text
        for text_ in ("auth_session_ref", "session_id", "run_id", ref, "client-session-token"):
            assert text_ not in response.text
        assert "client-run-token" not in response.text
        items = {item["id"]: item for item in response.json()["items"]}
        assert set(items) == {linked, erased, erased_no_context}
        for event_id in (erased, erased_no_context):
            assert items[event_id]["metadata"] == {"redacted": "erased_subject"}


async def test_the_memory_filter(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    shared = await world.context(workspace, owner, private=False)
    memory = uuid.UUID(await world.memory(shared))
    by_column = await world.event(
        workspace, context_id=shared, context_private=False, memory_id=memory
    )
    by_content = await world.event(
        workspace,
        operation="recall",
        context_id=shared,
        context_private=False,
        event_metadata={"content_memory_ids": [str(memory)]},
    )
    by_forget = await world.event(
        workspace,
        operation="forget",
        context_id=shared,
        context_private=False,
        event_metadata={"memory_ids": [str(memory)]},
    )
    by_request = await world.event(
        workspace,
        outcome="denied",
        event_metadata={"requested_memory_id": str(memory), "access": "read"},
    )
    by_shadow = await world.event(
        workspace, operation="recall", event_metadata={"memory_ids": [str(memory)]}
    )
    await world.event(workspace, context_id=shared, context_private=False, memory_id=uuid.uuid4())

    params = {"memory_id": str(memory)}
    world.sign_in(owner)
    assert _ids(await world.client.get(_ws_url(workspace), params=params)) == {
        by_column,
        by_content,
        by_forget,
    }
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    assert _ids(
        await world.client.get(ADMIN_URL, params={**params, "workspace_id": str(workspace)})
    ) == {by_column, by_content, by_forget, by_request, by_shadow}


@dataclass
class CrossContext:
    reader: str
    workspace: uuid.UUID
    secondary: uuid.UUID
    primary_memory: str
    secondary_memory: str
    recall: int


async def _cross_context_recall(w: World, *, secondary_private: bool) -> CrossContext:
    """A recall row recorded on the shared primary context whose
    ``content_memory_ids`` also name a memory of a second context (the
    writer records the first context of ``context_ids`` only)."""
    reader_id = await w.user("reader")
    owner = await w.user("owner")
    workspace = await w.workspace(owner, {reader_id: "admin"})
    primary = await w.context(workspace, owner, private=False)
    secondary = await w.context(workspace, owner, private=secondary_private)
    primary_memory = await w.memory(primary)
    secondary_memory = await w.memory(secondary)
    recall = await w.event(
        workspace,
        operation="recall",
        context_id=primary,
        context_private=False,
        event_metadata={
            "content_memory_ids": [primary_memory, secondary_memory],
            "content_count": 2,
        },
    )
    return CrossContext(reader_id, workspace, secondary, primary_memory, secondary_memory, recall)


async def _item(w: World, url: str, event_id: int, **params: str) -> dict[str, Any] | None:
    response = await w.client.get(url, params=params)
    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["items"]}
    return items.get(event_id)


async def test_a_cross_context_recall_answers_the_ids_of_visible_contexts_only(
    world: World,
) -> None:
    """Shared primary, private secondary: the workspace reader gets the
    primary's id and not the secondary's, in the answer and in the filter.
    The system admin gets both."""
    c = await _cross_context_recall(world, secondary_private=True)

    world.sign_in(c.reader)
    item = await _item(world, _ws_url(c.workspace), c.recall)
    assert item is not None
    assert item["metadata"] == {"content_memory_ids": [c.primary_memory], "content_count": 2}
    url = _ws_url(c.workspace)
    assert await _item(world, url, c.recall, memory_id=c.primary_memory) is not None
    assert await _item(world, url, c.recall, memory_id=c.secondary_memory) is None

    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    admin = await _item(world, ADMIN_URL, c.recall, workspace_id=str(c.workspace))
    assert admin is not None
    assert admin["metadata"]["content_memory_ids"] == [c.primary_memory, c.secondary_memory]
    assert (
        await _item(
            world,
            ADMIN_URL,
            c.recall,
            workspace_id=str(c.workspace),
            memory_id=c.secondary_memory,
        )
        is not None
    )


async def test_a_secondary_context_turned_private_later_drops_its_ids(world: World) -> None:
    """Both shared when the recall ran (the writer refuses mixed privacy):
    both ids are answered; once the secondary is private, its id is not,
    for a row already written."""
    c = await _cross_context_recall(world, secondary_private=False)
    url = _ws_url(c.workspace)
    world.sign_in(c.reader)
    item = await _item(world, url, c.recall)
    assert item is not None
    assert item["metadata"]["content_memory_ids"] == [c.primary_memory, c.secondary_memory]
    assert await _item(world, url, c.recall, memory_id=c.secondary_memory) is not None

    await world.make_private(c.secondary)

    item = await _item(world, url, c.recall)
    assert item is not None
    assert item["metadata"] == {"content_memory_ids": [c.primary_memory], "content_count": 2}
    assert await _item(world, url, c.recall, memory_id=c.secondary_memory) is None


async def test_the_reader_s_own_private_secondary_keeps_its_ids(world: World) -> None:
    reader_id = await world.user("reader")
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {reader_id: "admin"})
    primary = await world.context(workspace, reader_id, private=True)
    secondary = await world.context(workspace, reader_id, private=True)
    first, second = await world.memory(primary), await world.memory(secondary)
    recall = await world.event(
        workspace,
        operation="recall",
        context_id=primary,
        context_private=True,
        event_metadata={"content_memory_ids": [first, second]},
    )
    world.sign_in(reader_id)
    item = await _item(world, _ws_url(workspace), recall, memory_id=second)
    assert item is not None
    assert item["metadata"] == {"content_memory_ids": [first, second]}


async def test_an_id_without_a_memory_row(world: World) -> None:
    """A recall row may span contexts: an id whose memory row is gone has no
    context to check and is left out. Every other writer lists the row's own
    context, so a forget row keeps the id of a purged memory."""
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    shared = await world.context(workspace, owner, private=False)
    purged = str(uuid.uuid4())
    recall = await world.event(
        workspace,
        operation="recall",
        context_id=shared,
        context_private=False,
        event_metadata={"content_memory_ids": [purged], "content_count": 1},
    )
    forget = await world.event(
        workspace,
        operation="forget",
        context_id=shared,
        context_private=False,
        event_metadata={"memory_ids": [purged, str(uuid.uuid4())]},
    )
    url = _ws_url(workspace)
    world.sign_in(owner)
    response = await world.client.get(url)
    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["items"]}
    assert items[recall]["metadata"] == {"content_count": 1}
    assert purged in items[forget]["metadata"]["memory_ids"]
    assert _ids(await world.client.get(url, params={"memory_id": purged})) == {forget}

    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    assert _ids(
        await world.client.get(
            ADMIN_URL, params={"memory_id": purged, "workspace_id": str(workspace)}
        )
    ) == {recall, forget}


async def test_the_other_filters_are_exact(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    agent = uuid.uuid4()
    ref = "ab" * 16
    rows = {
        "credential_id": await world.event(
            workspace, principal_type="api_key", credential_id="key_pub_1"
        ),
        "client_id": await world.event(workspace, principal_type="oauth", client_id="client-1"),
        "auth_session_ref": await world.event(workspace, auth_session_ref=ref),
        "agent_id": await world.event(workspace, principal_type="api_key", agent_id=agent),
        "operation": await world.event(workspace, operation="export"),
        "outcome": await world.event(workspace, outcome="partial"),
        "surface": await world.event(workspace, surface="mcp"),
        "user_id": await world.event(workspace, user_id="someone-else"),
    }
    values = {
        "credential_id": "key_pub_1",
        "client_id": "client-1",
        "auth_session_ref": ref,
        "agent_id": str(agent),
        "operation": "export",
        "outcome": "partial",
        "surface": "mcp",
        "user_id": "someone-else",
    }
    world.sign_in(owner)
    for name, value in values.items():
        got = _ids(await world.client.get(_ws_url(workspace), params={name: value}))
        assert got == {rows[name]}, name
    got = _ids(await world.client.get(_ws_url(workspace), params={"principal_type": "oauth"}))
    assert got == {rows["client_id"]}


@pytest.mark.parametrize(
    "params",
    [
        {"operation": "read_everything"},
        {"outcome": "ok"},
        {"surface": "cli"},
        {"principal_type": "agent"},
        {"auth_session_ref": "not-hex"},
        {"user_id": "a\x00b"},
        {"limit": "0"},
        {"limit": "101"},
        {"cursor": "x" * 513},
        {"since": "2026-12-01T00:00:00"},
        {"until": "2026-12-01T00:00:00"},
        # The calendar floor: the default `since` would fall before year 1, or
        # the UTC of the bound does.
        {"until": "0001-01-03T00:00:00Z"},
        {"since": "0001-01-01T00:00:00+09:00", "until": "0001-01-02T00:00:00Z"},
        {"until": "9999-12-31T23:00:00-05:00"},
    ],
)
async def test_a_bad_value_is_a_422_and_writes_no_read_row(
    world: World, params: dict[str, str]
) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    world.sign_in(owner)
    assert (await world.client.get(_ws_url(workspace), params=params)).status_code == 422
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    assert (await world.client.get(ADMIN_URL, params=params)).status_code == 422
    assert await world.read_rows() == []


# --- time ------------------------------------------------------------------------------


async def test_an_aware_window_against_the_naive_column(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    base = utcnow().replace(microsecond=0) - timedelta(days=1)
    before = await world.event(workspace, occurred_at=base - timedelta(seconds=1))
    at_start = await world.event(workspace, occurred_at=base)
    inside = await world.event(workspace, occurred_at=base + timedelta(hours=1))
    at_end = await world.event(workspace, occurred_at=base + timedelta(hours=2))
    # The same instants in +09:00.
    jst = base.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=9)))
    params = {
        "since": jst.isoformat(),
        "until": (jst + timedelta(hours=2)).isoformat(),
    }
    world.sign_in(owner)
    response = await world.client.get(_ws_url(workspace), params=params)
    assert _ids(response) == {at_start, inside}
    assert before not in _ids(response) and at_end not in _ids(response)
    body = response.json()
    assert body["since"] == base.isoformat() + "Z"
    assert body["until"] == (base + timedelta(hours=2)).isoformat() + "Z"


async def test_the_default_window_is_seven_days_and_31_is_the_most(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    recent = await world.event(workspace, occurred_at=utcnow() - timedelta(days=6))
    older = await world.event(workspace, occurred_at=utcnow() - timedelta(days=8))
    world.sign_in(owner)
    assert _ids(await world.client.get(_ws_url(workspace))) == {recent}
    since = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    assert _ids(await world.client.get(_ws_url(workspace), params={"since": since})) == {
        recent,
        older,
    }
    too_wide = (datetime.now(UTC) - timedelta(days=32)).isoformat()
    response = await world.client.get(_ws_url(workspace), params={"since": too_wide})
    assert response.status_code == 422


async def test_the_cursor_pages_newest_first_once_each(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    stamp = utcnow() - timedelta(hours=1)
    # Two rows share a time: the id breaks the tie.
    ids = [
        await world.event(workspace, occurred_at=stamp - timedelta(seconds=n // 2))
        for n in range(5)
    ]
    world.sign_in(owner)
    seen: list[int] = []
    cursor = None
    pages = 0
    while True:
        params: dict[str, str] = {"limit": "2"}
        if cursor:
            params["cursor"] = cursor
        response = await world.client.get(_ws_url(workspace), params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        seen.extend(item["id"] for item in body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == 3
    expected = sorted(
        ids, key=lambda i: (stamp - timedelta(seconds=ids.index(i) // 2), i), reverse=True
    )
    assert seen == expected
    rows = await world.read_rows()
    assert [row.user_metadata["cursor_set"] for row in rows] == [False, True, True]


async def test_a_filter_with_no_match_answers_within_the_timeout(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    async with world.factory() as db:
        await db.execute(
            text(
                "INSERT INTO memory_access_events (workspace_id, user_id, principal_type, "
                "surface, operation, outcome, occurred_at, event_metadata) "
                "SELECT :w, 'bulk', 'session', 'rest', 'recall', 'success', "
                "now() AT TIME ZONE 'UTC' - (n || ' seconds')::interval, "
                "jsonb_build_object('memory_ids', jsonb_build_array(gen_random_uuid()::text)) "
                "FROM generate_series(1, 20000) AS n"
            ),
            {"w": workspace},
        )
        await db.commit()
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    params = {"workspace_id": str(workspace), "memory_id": str(uuid.uuid4())}
    response = await world.client.get(ADMIN_URL, params=params)
    assert _ids(response) == set()


async def test_a_page_past_the_statement_timeout_is_503_and_writes_no_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    await world.event(workspace)
    # The page's statement sleeps past a 50 ms timeout.
    monkeypatch.setattr(reader, "STATEMENT_TIMEOUT_MS", 50)
    original_and = reader.and_

    def slow_and(*clauses: Any) -> Any:
        return original_and(*clauses, text("pg_sleep(0.2) IS NOT NULL"))

    monkeypatch.setattr(reader, "and_", slow_and)
    world.sign_in(owner)
    response = await world.client.get(_ws_url(workspace))
    assert response.status_code == 503
    assert response.json()["error"] == "access_events_query_timeout"
    assert "items" not in response.text
    assert await world.read_rows() == []


# --- the read's audit row --------------------------------------------------------------


async def test_each_read_writes_one_row_with_the_filters_and_no_raw_user_id(
    world: World,
) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    shared = await world.context(workspace, owner, private=False)
    await world.event(workspace, context_id=shared, context_private=False, user_id="target-person")
    agent = uuid.uuid4()
    world.sign_in(owner)
    response = await world.client.get(
        _ws_url(workspace),
        params={
            "user_id": "target-person",
            "context_id": str(shared),
            "agent_id": str(agent),
            "credential_id": "key_pub_secretish",
            "client_id": "client-xyz",
            "auth_session_ref": "cd" * 16,
            "operation": "reference",
            "outcome": "success",
            "surface": "rest",
            "principal_type": "session",
            "limit": "7",
        },
    )
    assert response.status_code == 200, response.text
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    admin_response = await world.client.get(ADMIN_URL, params={"workspace_id": str(workspace)})
    assert admin_response.status_code == 200

    ws_row, admin_row = await world.read_rows()
    assert ws_row.user_id == owner
    assert ws_row.resource == f"workspace:{workspace}"
    meta = ws_row.user_metadata
    assert meta["workspace_id"] == str(workspace)
    assert meta["context_id"] == str(shared)
    assert meta["agent_id"] == str(agent)
    assert meta["operation"] == "reference"
    assert meta["limit"] == 7
    assert meta["count"] == 0  # the user filter matched no row with the agent filter
    assert meta["cursor_set"] is False
    assert meta["user_id_filter"] is True
    assert meta["user_id_filter_hash"] == reader.user_filter_hash("target-person")
    assert meta["credential_id_filter"] is True
    assert meta["client_id_filter"] is True
    assert meta["auth_session_ref_filter"] is True
    stored = str(meta)
    for raw in ("target-person", "key_pub_secretish", "client-xyz", "cd" * 16):
        assert raw not in stored
    assert meta["since"].endswith("Z") and meta["until"].endswith("Z")
    # The row carries the keys the export knows, and the keyed hash it leaves out.
    assert set(meta) == set(ENVELOPE_METADATA_KEYS[ACCESS_EVENTS_READ_ACTION]) | {
        "user_id_filter_hash"
    }

    assert admin_row.user_id == SYSTEM_ADMIN["user_id"]
    assert admin_row.resource == "memory_access_events"
    assert admin_row.user_metadata["user_id_filter"] is False
    assert admin_row.user_metadata["user_id_filter_hash"] is None
    assert admin_row.user_metadata["count"] == 1


async def test_the_audit_log_read_answers_the_row_without_the_hash(world: World) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    world.sign_in(owner)
    response = await world.client.get(_ws_url(workspace), params={"user_id": "target-person"})
    assert response.status_code == 200
    world.sign_in(SYSTEM_ADMIN["user_id"], admin=True)
    audit = await world.client.get(
        "/api/v1/admin/audit-logs",
        params={"action": ACCESS_EVENTS_READ_ACTION, "user_id": owner},
    )
    assert audit.status_code == 200, audit.text
    entry = audit.json()["entries"][0]
    assert entry["category"] == "audit_read"
    assert entry["metadata"]["user_id_filter"] is True
    assert "user_id_filter_hash" not in entry["metadata"]


async def test_a_read_whose_row_cannot_be_stored_answers_no_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await world.user("owner")
    workspace = await world.workspace(owner, {})
    await world.event(workspace, user_id="visible-row-user")

    async def refuse(self: AsyncSession) -> None:
        raise RuntimeError("commit refused")

    world.sign_in(owner)
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", refuse)
        response = await world.client.get(_ws_url(workspace))
    assert response.status_code == 500
    assert "visible-row-user" not in response.text
    assert await world.read_rows() == []
