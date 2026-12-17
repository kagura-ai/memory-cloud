"""``supersedes_shorter`` on Postgres (#3218): a replacement under half the old length.

The rule is pinned in tests/services/test_write_lint.py. These show that every
write path accepting ``supersedes`` carries it, that it never speaks about a
memory the caller may not read (another member's, another context's, a
deleted one, one an enforced agent binding hides), that it sits next to the
#3210 ``supersede_sibling`` entries and that the replaced row is loaded once
for both rules. Stubs as in test_3210_supersede_siblings_db.py.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import event

from models.schemas import RememberRequest
from services.memory_service import MemoryService
from tests.integration.test_2308_accept_supersede_candidate_db import (
    _scope,
    quiet_write,  # noqa: F401  (the fixture, applied to every test below)
)
from tests.integration.test_3210_supersede_siblings_db import (
    _delete,
    _mem,
    _other_context,
    _owner,
    _replace,
    _siblings,
)
from tests.integration.test_identity_link_writes_db import _seed

pytestmark = pytest.mark.usefixtures("quiet_write")

LONG = "The office opens at nine, closes at six, and the lobby desk is staffed. " * 9
SHORT = "The office opens at ten now."
CODE = "supersedes_shorter"


def _shorter(response) -> list[dict[str, Any]]:
    return [h.model_dump(exclude_none=True) for h in response.lint if h.code == CODE]


async def _long_old(db, ctx, author, *, candidate: UUID | None = None, age: int = 100) -> UUID:
    return await _mem(db, ctx, author, age_minutes=age, summary=LONG, candidate=candidate)


async def _ready(db, ws, ctx) -> None:
    await db.commit()
    await db.refresh(ws)
    await db.refresh(ctx)


def _request(supersedes: UUID | None, summary: str = SHORT) -> RememberRequest:
    return RememberRequest(
        summary=summary, content=summary, type="fact", importance=0.5, supersedes=supersedes
    )


@pytest.mark.asyncio
async def test_remember_asks_with_numbers_only(db_session):
    owner, ws, ctx = await _scope(db_session)
    x = await _long_old(db_session, ctx, await _owner(db_session, owner))
    await _ready(db_session, ws, ctx)

    response = await _replace(db_session, owner, ws, ctx, SHORT, x)

    (hint,) = _shorter(response)
    assert hint["subject"] == str(x)
    assert "against" in hint["hint"] and "office opens at nine" not in hint["hint"]
    # REST POST /memory/remember returns this response model as is.
    assert CODE in [h["code"] for h in response.model_dump(mode="json")["lint"]]


@pytest.mark.asyncio
async def test_a_replacement_of_similar_length_is_silent(db_session):
    owner, ws, ctx = await _scope(db_session)
    x = await _long_old(db_session, ctx, await _owner(db_session, owner))
    await _ready(db_session, ws, ctx)

    response = await MemoryService(db_session).remember(
        RememberRequest(
            summary=LONG[:300],
            content=LONG + " Now from ten.",
            type="fact",
            importance=0.5,
            supersedes=x,
        ),
        user_id=owner,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )

    assert _shorter(response) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("atomic", [True, False])
async def test_a_batch_item_carries_it(db_session, atomic):
    owner, ws, ctx = await _scope(db_session)
    x = await _long_old(db_session, ctx, await _owner(db_session, owner))
    await _ready(db_session, ws, ctx)
    svc = MemoryService(db_session)
    requests = [_request(x), _request(None, "an unrelated memory for the batch")]
    kwargs = {
        "user_id": owner,
        "client": "pytest",
        "current_context_id": ctx.id,
        "current_workspace_id": ws.id,
    }
    if atomic:
        responses = await svc.remember_many(requests, **kwargs)
    else:
        # remember_batch without atomic writes each item through remember().
        responses = [await svc.remember(r, **kwargs, tag_canonical=None) for r in requests]

    assert [h["subject"] for h in _shorter(responses[0])] == [str(x)]
    assert _shorter(responses[1]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["other_member", "other_context", "deleted", "binding"])
async def test_silent_for_a_memory_the_caller_may_not_read(db_session, how):
    if how == "other_member":
        a, b, ws, ctx, _ = await _seed(db_session, private=False, link=False)
        x = await _long_old(db_session, ctx, b)
        owner = a.user_id
    else:
        owner, ws, ctx = await _scope(db_session)
        me = await _owner(db_session, owner)
        home = await _other_context(db_session, ws, owner) if how == "other_context" else ctx
        x = await _long_old(db_session, home, me)
        if how == "deleted":
            await _delete(db_session, x)
    await _ready(db_session, ws, ctx)

    async def deny(db, rows, *, operation, user_id):
        return [r for r in rows if r.id != x], sum(1 for r in rows if r.id == x)

    if how == "binding":
        with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny):
            response = await _replace(db_session, owner, ws, ctx, SHORT, x)
    else:
        response = await _replace(db_session, owner, ws, ctx, SHORT, x)

    assert response.status == "success"
    assert _shorter(response) == []


@pytest.mark.asyncio
async def test_both_entries_together_and_the_row_is_loaded_once(db_session):
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _long_old(db_session, ctx, me)
    sibling = await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    await _ready(db_session, ws, ctx)

    plain_loads: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        # The whole replaced row by its id alone: what both rules read.
        text = " ".join(statement.split())
        if (
            text.startswith("SELECT memories.id, memories.user_id")
            and text.endswith("FROM memories WHERE memories.id = $1::UUID")
            and x in tuple(parameters or ())
        ):
            plain_loads.append(text)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        response = await _replace(db_session, owner, ws, ctx, SHORT, x)
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert [h.code for h in response.lint if h.code in (CODE, "supersede_sibling")] == [
        CODE,
        "supersede_sibling",
    ]
    assert [s["subject"] for s in _siblings(response)] == [str(sibling)]
    assert len(plain_loads) == 1


@pytest.mark.asyncio
async def test_a_failed_lookup_leaves_the_write_successful(db_session):
    owner, ws, ctx = await _scope(db_session)
    x = await _long_old(db_session, ctx, await _owner(db_session, owner))
    await _ready(db_session, ws, ctx)

    with patch(
        "services.memory_service.supersedes_shorter_hints",
        side_effect=RuntimeError("lint down"),
    ):
        response = await _replace(db_session, owner, ws, ctx, SHORT, x)

    assert response.status == "success"
    assert _shorter(response) == []


@pytest.mark.asyncio
async def test_no_supersedes_means_no_lookup(db_session):
    owner, ws, ctx = await _scope(db_session)
    probe = AsyncMock(return_value=[])
    with patch.object(MemoryService, "_supersede_hints", probe):
        await MemoryService(db_session).remember(
            _request(None),
            user_id=owner,
            client="pytest",
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
        )
    probe.assert_not_awaited()
