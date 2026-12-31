"""The creation source of a memory (#3346): what decides it, without a database.

Only what the authentication adapters verified decides the source; everything
else is unknown. ``source_ref`` is assigned where a row is built and nowhere
else.

The last section reads which of a person's own memories carry which OAuth
client's reference (#3365) and needs the DB container (``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from auth.agent_scope import AgentScope, set_agent_scope
from auth.history_principal import set_history_principal
from models.auth import Context, Workspace, WorkspaceMember, WorkspaceRole
from models.memory import VERSIONED_FIELDS, Memory
from models.memory_source import (
    SOURCE_KIND_AGENT,
    SOURCE_KIND_API_KEY,
    SOURCE_KIND_OAUTH_CLIENT,
    MemorySource,
)
from models.schemas import PatchMemoryRequest, RememberRequest, UpdateMemoryRequest
from services.memory_listing import compile_memory_filters, recall_row_predicates
from services.memory_source import (
    ClientSource,
    SourceIdentity,
    current_source_identity,
    own_oauth_client_sources,
    parse_source_ref_filter,
    public_source_ref,
    resolve_source_ref,
)
from utils.datetime import utcnow
from utils.public_id import PublicIdPrefix, new_public_id

SRC = Path(__file__).resolve().parents[2] / "src"
REF = "msrc_" + "a" * 22
KEY = "akey_" + "0" * 22


@pytest.fixture(autouse=True)
def _no_principal() -> Iterator[None]:
    set_history_principal()
    set_agent_scope(None)
    yield
    set_history_principal()
    set_agent_scope(None)


def test_an_oauth_client_is_its_client_id() -> None:
    set_history_principal("oauth", client_id="oauth_one")
    assert current_source_identity() == SourceIdentity(SOURCE_KIND_OAUTH_CLIENT, "oauth_one")


def test_an_api_key_is_its_public_id_and_an_agent_key_its_agent() -> None:
    set_history_principal("api_key", credential_id=KEY, key_prefix="kagura_abcd")
    assert current_source_identity() == SourceIdentity(SOURCE_KIND_API_KEY, KEY)
    agent = AgentScope(agent_id=uuid4(), enforcement_mode="enforce")
    set_agent_scope(agent)
    assert current_source_identity() == SourceIdentity(SOURCE_KIND_AGENT, str(agent.agent_id))


@pytest.mark.parametrize(
    ("kind", "ids"),
    [
        # A cookie names a person, not a client.
        ("session", {"session_ref": "ref"}),
        ("resource_token", {"credential_id": "rtok_" + "0" * 22}),
        ("management_grant", {"credential_id": str(uuid4())}),
        ("system", {}),
        ("operator", {}),
        ("unknown", {}),
        # Half an identity is none.
        ("oauth", {}),
        ("api_key", {}),
        ("oauth", {"client_id": "x" * 65}),
    ],
)
async def test_everything_else_is_unknown_and_asks_nothing(kind, ids) -> None:
    set_history_principal(kind, **ids)
    db = AsyncMock()
    assert current_source_identity() is None
    assert await resolve_source_ref(db, uuid4()) is None
    assert db.mock_calls == []


def test_a_request_without_a_principal_is_unknown() -> None:
    assert current_source_identity() is None


@pytest.mark.parametrize("value", ["unknown", REF, new_public_id(PublicIdPrefix.MEMORY_SOURCE)])
def test_the_filter_takes_a_reference_or_unknown(value: str) -> None:
    assert parse_source_ref_filter(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "Unknown",
        "oauth_abc",  # a registration's own id is not a reference
        KEY,
        "A Client Name",
        REF[:-1],
        REF + "a",
        REF + "\n",
        "unknown\n",
        [REF],
        {"eq": REF},
        True,
    ],
)
def test_the_filter_refuses_anything_else(value) -> None:
    with pytest.raises(ValueError, match="source_ref must be the source_ref of a memory"):
        parse_source_ref_filter(value)
    with pytest.raises(ValueError, match="source_ref must be the source_ref of a memory"):
        compile_memory_filters({"source_ref": value})


def test_an_unrecorded_source_reads_unknown() -> None:
    assert public_source_ref(None) == "unknown"
    assert public_source_ref(REF) == REF


def test_no_request_can_name_a_source() -> None:
    for model in (RememberRequest, UpdateMemoryRequest, PatchMemoryRequest):
        assert "source_ref" not in model.model_fields


def test_the_source_is_not_versioned_hashed_or_projected_from_recall() -> None:
    from services import sync_resume

    assert "source_ref" not in VERSIONED_FIELDS
    assert "source_ref" not in Path(sync_resume.__file__).read_text(encoding="utf-8")
    # recall refuses the key; the row filters taken from a recall never carry it.
    assert recall_row_predicates({"source_ref": REF}) == []


def test_only_a_new_row_gets_a_source() -> None:
    """``source_ref`` is given to ``Memory(...)`` in two places and written
    nowhere else: no attribute assignment and no UPDATE names it."""
    built: list[str] = []
    written: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        # Its own unrelated column of that name (a billing reference).
        if path.name == "integration_entitlements.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "source_ref" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                named = any(k.arg == "source_ref" for k in node.keywords)
                if named and getattr(node.func, "id", None) == "Memory":
                    built.append(path.name)
                elif named and getattr(node.func, "attr", None) in ("values", "update"):
                    written.append(path.name)
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target]
                if isinstance(node, ast.AugAssign | ast.AnnAssign)
                else []
            )
            written += [
                path.name
                for t in targets
                if isinstance(t, ast.Attribute) and t.attr == "source_ref"
            ]
    assert sorted(built) == ["context_service.py", "memory_service.py"]
    assert written == []


def test_one_module_reads_the_source_rows() -> None:
    """A memory read never joins ``memory_sources``: it returns the stored
    reference, so a deleted source row changes no memory."""
    readers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if path.parent != SRC / "models"
        and any(n in path.read_text(encoding="utf-8") for n in ("MemorySource", "memory_sources"))
    }
    assert readers == {"services/memory_source.py"}


# --- which references a person's own memories carry (#3365) -----------------


async def _workspace(
    db,
    *members: tuple[str, WorkspaceRole],
    allowed_context_ids: list[str] | None = None,
) -> tuple[UUID, UUID]:
    """A workspace with one context and the given members: ``(workspace, context)``."""
    ws_id, ctx_id = uuid4(), uuid4()
    # A plan with a seat for every member of these tests.
    db.add(
        Workspace(id=ws_id, name=f"ws-{ws_id.hex[:8]}", owner_user_id="somebody", plan_name="pro")
    )
    await db.flush()
    for user_id, role in members:
        db.add(
            WorkspaceMember(
                workspace_id=ws_id,
                user_id=user_id,
                role=role,
                allowed_context_ids=allowed_context_ids,
            )
        )
    db.add(
        Context(
            id=ctx_id,
            workspace_id=ws_id,
            name=f"c_{ctx_id.hex[:8]}",
            display_name="C",
            created_by="somebody",
            is_private=False,
        )
    )
    await db.flush()
    return ws_id, ctx_id


async def _source(
    db, workspace_id: UUID, client_id: str, kind: str = SOURCE_KIND_OAUTH_CLIENT
) -> str:
    ref = new_public_id(PublicIdPrefix.MEMORY_SOURCE)
    db.add(MemorySource(workspace_id=workspace_id, kind=kind, subject=client_id, public_id=ref))
    await db.flush()
    return ref


async def _memory(db, workspace_id: UUID, context_id: UUID, user_id: str, ref: str, **over) -> None:
    db.add(
        Memory(
            id=uuid4(),
            user_id=user_id,
            workspace_id=workspace_id,
            context_id=context_id,
            summary="a summary",
            content="c",
            type="note",
            client="pytest",
            source_ref=ref,
            **over,
        )
    )
    await db.flush()


def _ids() -> tuple[str, str]:
    return f"u-{uuid4().hex[:8]}", f"oauth_{uuid4().hex[:12]}"


async def test_a_client_that_wrote_nothing_has_no_source(db_session) -> None:
    user, client = _ids()
    await _workspace(db_session, (user, WorkspaceRole.OWNER))
    assert await own_oauth_client_sources(db_session, user_id=user, client_ids=[client]) == {}


async def test_each_workspace_the_person_used_a_client_in_is_an_entry(db_session) -> None:
    user, client = _ids()
    other_client = f"oauth_{uuid4().hex[:12]}"
    expected = set()
    for _ in range(2):
        ws, ctx = await _workspace(db_session, (user, WorkspaceRole.OWNER))
        ref = await _source(db_session, ws, client)
        # Two memories of one source are still one entry.
        await _memory(db_session, ws, ctx, user, ref)
        await _memory(db_session, ws, ctx, user, ref)
        expected.add(ClientSource(workspace_id=ws, source_ref=ref))
    other_ref = await _source(db_session, ws, other_client)
    await _memory(db_session, ws, ctx, user, other_ref)

    sources = await own_oauth_client_sources(
        db_session, user_id=user, client_ids=[client, other_client]
    )

    assert set(sources) == {client, other_client}
    assert len(sources[client]) == 2 and set(sources[client]) == expected
    assert sources[other_client] == [ClientSource(workspace_id=ws, source_ref=other_ref)]


async def test_a_workspace_the_person_is_not_a_member_of_is_left_out(db_session) -> None:
    user, client = _ids()
    ws, ctx = await _workspace(db_session, ("somebody", WorkspaceRole.OWNER))
    await _memory(db_session, ws, ctx, user, await _source(db_session, ws, client))
    assert await own_oauth_client_sources(db_session, user_id=user, client_ids=[client]) == {}


async def test_another_members_use_of_the_client_is_not_told(db_session) -> None:
    user, client = _ids()
    ws, ctx = await _workspace(
        db_session, (user, WorkspaceRole.OWNER), ("colleague", WorkspaceRole.ADMIN)
    )
    ref = await _source(db_session, ws, client)
    await _memory(db_session, ws, ctx, "colleague", ref)
    # A memory of the caller that another client wrote does not count.
    await _memory(db_session, ws, ctx, user, await _source(db_session, ws, "oauth_other"))

    assert await own_oauth_client_sources(db_session, user_id=user, client_ids=[client]) == {}
    assert await own_oauth_client_sources(db_session, user_id="colleague", client_ids=[client]) == {
        client: [ClientSource(workspace_id=ws, source_ref=ref)]
    }


async def test_a_memory_in_the_trash_does_not_count(db_session) -> None:
    user, client = _ids()
    ws, ctx = await _workspace(db_session, (user, WorkspaceRole.OWNER))
    ref = await _source(db_session, ws, client)
    await _memory(db_session, ws, ctx, user, ref, deleted_at=utcnow())
    assert await own_oauth_client_sources(db_session, user_id=user, client_ids=[client]) == {}


async def test_a_context_outside_the_members_list_does_not_count(db_session) -> None:
    """The entry leads to memories the caller can list: one it cannot read any
    more gives none."""
    user, client = _ids()
    ws, ctx = await _workspace(
        db_session, (user, WorkspaceRole.MEMBER), allowed_context_ids=[str(uuid4())]
    )
    ref = await _source(db_session, ws, client)
    await _memory(db_session, ws, ctx, user, ref)
    assert await own_oauth_client_sources(db_session, user_id=user, client_ids=[client]) == {}

    member = (
        await db_session.execute(select(WorkspaceMember).where(WorkspaceMember.user_id == user))
    ).scalar_one()
    member.allowed_context_ids = [str(ctx)]
    await db_session.flush()
    sources = await own_oauth_client_sources(db_session, user_id=user, client_ids=[client])
    assert sources == {client: [ClientSource(workspace_id=ws, source_ref=ref)]}


async def test_only_the_oauth_clients_asked_for_are_returned(db_session) -> None:
    user, client = _ids()
    ws, ctx = await _workspace(db_session, (user, WorkspaceRole.OWNER))
    for subject, kind in ((client, SOURCE_KIND_API_KEY), ("oauth_other", SOURCE_KIND_OAUTH_CLIENT)):
        await _memory(db_session, ws, ctx, user, await _source(db_session, ws, subject, kind))
    assert await own_oauth_client_sources(db_session, user_id=user, client_ids=[client]) == {}


async def test_one_workspace_limits_the_sources(db_session) -> None:
    user, client = _ids()
    entries = {}
    for _ in range(2):
        ws, ctx = await _workspace(db_session, (user, WorkspaceRole.OWNER))
        ref = await _source(db_session, ws, client)
        await _memory(db_session, ws, ctx, user, ref)
        entries[ws] = ClientSource(workspace_id=ws, source_ref=ref)

    for ws, entry in entries.items():
        assert await own_oauth_client_sources(
            db_session, user_id=user, client_ids=[client], workspace_id=ws
        ) == {client: [entry]}
    assert (
        await own_oauth_client_sources(
            db_session, user_id=user, client_ids=[client], workspace_id=uuid4()
        )
        == {}
    )


async def test_no_client_asks_nothing() -> None:
    db = AsyncMock()
    assert await own_oauth_client_sources(db, user_id="u", client_ids=[]) == {}
    assert db.mock_calls == []
