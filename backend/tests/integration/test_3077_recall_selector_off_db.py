"""#3077: the MCP recall tool never runs the LLM selector, on Postgres.

A context with ``llm_selector_enabled`` stored on, on a plan that lists the
feature, with three memories that carry content. The MCP recall handler — the
one door that used to opt in — is driven on the database; the model call and
the provider are replaced by stand-ins that fail the test if they are awaited.
Stubbed at the module boundary only: the embedding task, the Redis quota,
``hybrid_search`` (a fixed candidate order) and the tool-usage log.

The handler commits (the context's last-used stamp, the access statistics),
so the test deletes what it wrote by its own owners and workspaces: a later
file in the same CI shard reads whole tables and expects them empty.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select

from models.auth import Context, User, Workspace, WorkspaceMember, WorkspaceRole
from models.llm_call_log import LLMCallLog
from models.memory import Memory
from models.operation_history import OperationHistory
from models.schemas import RememberRequest
from repositories.config_repository import ContextSearchConfigRepository
from services.memory_service import MemoryService
from services.quota_service import DailyReservation

BODY = (
    "The deploy pipeline runs on every merge to main and takes about nine minutes. "
    "Rollbacks use the previous image tag and never rebuild from source code. "
    "Database migrations run before the new containers start serving traffic. "
)


# (owner user id, workspace id) of every scope the running test committed.
_created: list[tuple[str, UUID]] = []


@pytest.fixture(autouse=True)
async def _delete_committed_rows(db_session):
    """Delete every row the test committed, by its own owners and workspaces."""
    _created.clear()
    yield
    owners = [owner for owner, _ in _created]
    workspaces = [ws_id for _, ws_id in _created]
    await db_session.rollback()
    await db_session.execute(delete(LLMCallLog).where(LLMCallLog.workspace_id.in_(workspaces)))
    await db_session.execute(
        delete(OperationHistory).where(OperationHistory.workspace_id.in_(workspaces))
    )
    await db_session.execute(delete(Memory).where(Memory.workspace_id.in_(workspaces)))
    await db_session.execute(delete(Context).where(Context.workspace_id.in_(workspaces)))
    await db_session.execute(
        delete(WorkspaceMember).where(WorkspaceMember.workspace_id.in_(workspaces))
    )
    await db_session.execute(delete(Workspace).where(Workspace.id.in_(workspaces)))
    await db_session.execute(delete(User).where(User.user_id.in_(owners)))
    await db_session.commit()
    _created.clear()


@pytest.fixture
def quiet_write():
    quota = MagicMock(
        check_memory_quota=AsyncMock(return_value=(True, None)),
        check_memories_per_day=AsyncMock(return_value=None),
        reserve_memories_per_day=AsyncMock(
            return_value=DailyReservation(key="quota:test:memories:day", count=1)
        ),
        release_memories_per_day=AsyncMock(return_value=None),
    )
    with (
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
        patch("services.quota_service.QuotaService", return_value=quota),
    ):
        yield quota


async def _scope(db, *, selector_on: bool = True) -> tuple[str, Workspace, Context]:
    owner = f"sel_{uuid4().hex[:8]}"
    db.add(User(email=f"{owner}@test.example", user_id=owner, name=owner, role="user"))
    await db.flush()
    ws = Workspace(
        id=uuid4(),
        name=f"sel-ws-{uuid4().hex[:8]}",
        plan_name="pro",
        owner_user_id=owner,
        daily_api_limit=5000,
        weekly_api_limit=25000,
    )
    db.add(ws)
    await db.flush()
    _created.append((owner, ws.id))
    db.add(WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER))
    ctx = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"sel-ctx-{uuid4().hex[:8]}",
        created_by=owner,
        is_private=False,
    )
    db.add(ctx)
    await db.flush()
    config = await ContextSearchConfigRepository(db).create_or_get(ctx.id)
    config.llm_selector_enabled = selector_on
    await db.commit()
    return owner, ws, ctx


async def _remember(db, owner, ws, ctx, summary: str, content: str) -> UUID:
    result = await MemoryService(db).remember(
        RememberRequest(summary=summary, content=content, type="fact", importance=0.6),
        user_id=owner,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )
    return result.memory_id


@pytest.mark.asyncio
async def test_the_mcp_recall_tool_never_runs_the_selector(db_session, quiet_write):
    from mcp_server.tools.memory import handle_recall

    owner, ws, ctx = await _scope(db_session, selector_on=True)
    contents = [BODY, "Pasta on Fridays, salad on Mondays.", BODY + "Second copy."]
    ids = [
        await _remember(db_session, owner, ws, ctx, "Deploy pipeline facts", contents[0]),
        await _remember(db_session, owner, ws, ctx, "Office lunch menu", contents[1]),
        await _remember(db_session, owner, ws, ctx, "Rollback notes", contents[2]),
    ]

    async def get_db():
        yield db_session

    selector = AsyncMock(side_effect=AssertionError("the selector ran"))
    provider = AsyncMock(side_effect=AssertionError("the selector ran"))
    with (
        patch("db.base.get_db", get_db),
        patch("mcp_server.tools.memory._log_tool_usage", AsyncMock()),
        patch(
            "services.search_service.SearchService.hybrid_search",
            AsyncMock(
                return_value=[{"id": str(m), "score": 0.9 - 0.1 * i} for i, m in enumerate(ids)]
            ),
        ),
        patch("services.recall_selector.run_selector", new=selector),
        patch("services.llm_service.LLMService.complete_json", new=provider),
    ):
        result = await handle_recall(
            {"query": "how do rollbacks work", "context_id": str(ctx.id), "k": 5, "full": 3},
            owner,
            ws.id,
        )
    reply = json.loads(result[0].text)

    assert "selector" not in reply
    rows = reply["results"]
    assert [r["memory_id"] for r in rows] == [str(m) for m in ids]
    assert [r["content"] for r in rows] == contents
    assert all("spans" not in r for r in rows)
    selector.assert_not_awaited()
    provider.assert_not_awaited()
    completions = (
        (
            await db_session.execute(
                select(LLMCallLog).where(
                    LLMCallLog.workspace_id == ws.id, LLMCallLog.call_type == "completion"
                )
            )
        )
        .scalars()
        .all()
    )
    assert completions == []
