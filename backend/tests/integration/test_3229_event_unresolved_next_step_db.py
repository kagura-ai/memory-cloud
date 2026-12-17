"""The next step an unresolved ``event_phrase`` gets in the write reply (#3229).

The reply's ``lint`` carries an ``event_unresolved`` entry next to the
``event_unresolved`` key: for ``unknown_phrase`` send ``event_start`` /
``event_end`` in ``details_patch``, for ``no_observed_at`` send
``observed_at``. Here, on Postgres, each advised call does resolve the row and
keeps the other details keys, and the entry is gone afterwards.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from auth.workspace_roles import WorkspaceRole
from models.auth import Context, User, Workspace, WorkspaceMember
from models.memory import SOURCE_TYPE_MANUAL, Memory
from models.schemas import UpdateMemoryRequest
from services.memory_service import MemoryService

UNKNOWN = {"note": "keep", "observed_at": "2026-12-17", "event_phrase": "今度の土曜日"}
NO_ANCHOR = {"note": "keep", "event_phrase": "yesterday"}


@pytest_asyncio.fixture(loop_scope="session")
async def env(db_session):
    uid = f"e2e-unresolved-{uuid.uuid4().hex[:8]}"
    ws_id = uuid.uuid4()
    db_session.add(
        User(
            email=f"{uid}@example.test",
            user_id=uid,
            name="Unresolved E2E",
            role="user",
            is_initial_admin=False,
            auth_method="oauth",
            auth_provider="google",
        )
    )
    await db_session.flush()
    db_session.add(
        Workspace(
            id=ws_id,
            name=f"ws-{uuid.uuid4().hex[:8]}",
            plan_name="free",
            owner_user_id=uid,
            daily_api_limit=500,
            weekly_api_limit=2500,
        )
    )
    db_session.add(WorkspaceMember(workspace_id=ws_id, user_id=uid, role=WorkspaceRole.OWNER))
    await db_session.flush()
    ctx = Context(id=uuid.uuid4(), workspace_id=ws_id, name="unresolved", created_by=uid)
    db_session.add(ctx)
    await db_session.flush()
    ids = {}
    for name, details in (("unknown", UNKNOWN), ("no_anchor", NO_ANCHOR)):
        memory = Memory(
            id=uuid.uuid4(),
            user_id=uid,
            workspace_id=ws_id,
            context_id=ctx.id,
            summary="The sheep shearing is planned for a Saturday at the farm.",
            content="The sheep shearing is planned for a Saturday at the farm.",
            type="event",
            client="test",
            tags=["farm"],
            source_type=SOURCE_TYPE_MANUAL,
            details=dict(details),
            embedding_status="success",
        )
        db_session.add(memory)
        ids[name] = memory.id
    await db_session.flush()
    return {"uid": uid, "ctx": ctx.id, **ids}


async def _update(db_session, env, **fields):
    svc = MemoryService(db_session)
    with (
        patch("services.memory_service.update_memory_payload_in_qdrant", new=AsyncMock()),
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
    ):
        return await svc.update_memory(
            UpdateMemoryRequest(**fields), user_id=env["uid"], current_context_id=env["ctx"]
        )


def _entry(response):
    return next((h for h in response.lint if h.code == "event_unresolved"), None)


@pytest.mark.asyncio(loop_scope="session")
async def test_an_unknown_phrase_names_details_patch_and_that_call_resolves_it(env, db_session):
    response = await _update(db_session, env, memory_id=env["unknown"], add_tags=["sheep"])
    entry = _entry(response)
    assert entry is not None and entry.subject == "今度の土曜日"
    assert "details_patch" in entry.hint and "event_start" in entry.hint

    response = await _update(
        db_session,
        env,
        memory_id=env["unknown"],
        details_patch={"event_start": "2026-12-19", "event_end": "2026-12-19"},
    )
    assert (response.event_start, response.event_end) == ("2026-12-19", "2026-12-19")
    assert _entry(response) is None
    stored = await db_session.get(Memory, env["unknown"])
    await db_session.refresh(stored)
    assert stored.details == {**UNKNOWN, "event_start": "2026-12-19", "event_end": "2026-12-19"}


@pytest.mark.asyncio(loop_scope="session")
async def test_no_observed_at_names_observed_at_and_that_call_resolves_it(env, db_session):
    response = await _update(db_session, env, memory_id=env["no_anchor"], add_tags=["sheep"])
    entry = _entry(response)
    assert entry is not None and entry.subject == "yesterday"
    assert "observed_at" in entry.hint

    response = await _update(db_session, env, memory_id=env["no_anchor"], observed_at="2026-12-17")
    assert (response.event_start, response.event_end) == ("2026-12-16", "2026-12-16")
    assert _entry(response) is None
    stored = await db_session.get(Memory, env["no_anchor"])
    await db_session.refresh(stored)
    assert stored.details["note"] == "keep"
