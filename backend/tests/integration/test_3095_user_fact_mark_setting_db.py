"""A context's ``user_fact_mark`` setting (#3095), on Postgres.

With ``user_fact_mark = 'off'`` on a context whose ``user_facts_lane`` is on, no
memory of the context is judged (no model call, no count on the daily cap, no
ledger row, no row or payload write), the backfill is blocked, and the lane
reads ``fact`` rows only. Marks stored before are kept and not read; back to
``auto``, a valid mark is used again with no second call. Stubbed at the
module boundary only, as in tests/integration/test_3076_user_fact_mark_plan_db.py
(whose harness this file reuses): the judge model, the vector store's payload
write, the daily counter's store and, through the #3014 lane harness, the
embedding task, the Redis quota and ``SearchService.hybrid_search``.

Not executed in the local unit run — needs the DB container.

These tests commit, so each deletes what it wrote.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import update

from models.config import ContextSearchConfig
from models.memory import Memory
from services.supersede_verify import embedded_text_digest
from tests.integration.test_3014_user_facts_lane_db import (
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _remember,
    quiet_write,  # noqa: F401 — fixture
)
from tests.integration.test_3068_user_fact_backfill_db import _Backfill
from tests.integration.test_3068_user_fact_mark_db import (
    KNEE,
    KNEE_BODY,
    _delete_extra_rows,  # noqa: F401 — autouse fixture
    _ledger,
    _row,
    _set_mark,
)
from tests.integration.test_3076_user_fact_mark_plan_db import (
    _delete_own_workspaces,  # noqa: F401 — fixture
    _Judge,
    _lane,
    _scoped,
)
from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

pytestmark = pytest.mark.usefixtures("quiet_write", "_delete_own_workspaces")


async def _setting(db, context_id: UUID, value: str) -> None:
    """Store the context's setting, committed (the search-config row exists:
    the #3014 harness's scope turned the lane on)."""
    await db.execute(
        update(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == context_id)
        .values(user_fact_mark=value)
    )
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("gated", [False, True])
async def test_a_context_set_to_off_is_never_judged(db_session, gated):
    owner, ws, ctx = await _scoped(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _setting(db_session, ctx.id, "off")

    judge = _Judge(gated=gated)
    assert await judge.mark(db_session, note) == "context_off"
    assert judge.calls == 0
    assert judge.counter.values == {}
    assert judge.payloads == []
    assert await _ledger(db_session, owner) == []
    row = await _row(db_session, note)
    assert row.user_fact is None and row.user_fact_digest is None


@pytest.mark.asyncio
async def test_a_stored_mark_is_kept_while_off_and_used_again_under_auto(db_session):
    owner, ws, ctx = await _scoped(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    judge = _Judge(gated=False)
    assert await judge.mark(db_session, note) == "marked"
    assert judge.calls == 1
    digest = embedded_text_digest(KNEE, KNEE_BODY)
    payloads = list(judge.payloads)

    await _setting(db_session, ctx.id, "off")
    row = await _row(db_session, note)
    assert row.user_fact is True and row.user_fact_digest == digest
    # No re-assert while off: no payload write, no call.
    assert await judge.mark(db_session, note) == "context_off"
    assert judge.payloads == payloads
    row = await _row(db_session, note)
    assert row.user_fact is True and row.user_fact_digest == digest

    await _setting(db_session, ctx.id, "auto")
    assert await judge.mark(db_session, note) == "reasserted"
    assert judge.calls == 1
    assert len(await _ledger(db_session, owner)) == 1


@pytest.mark.asyncio
async def test_the_backfill_is_blocked_for_a_context_set_to_off(db_session):
    owner, ws, ctx = await _scoped(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await db_session.execute(
        update(Memory).where(Memory.id == note).values(embedding_status="success")
    )
    await db_session.commit()
    await _setting(db_session, ctx.id, "off")

    judge = _Backfill()
    result = await judge.run(db_session, ctx.id)
    assert result.blocked == "context_off" and result.processed == 0
    assert judge.judged == [] and judge.counter.values == {}
    reassert = _Backfill()
    result = await reassert.run(db_session, ctx.id, reassert=True)
    assert result.blocked == "context_off" and result.processed == 0
    assert reassert.payloads == []
    assert await _ledger(db_session, owner) == []

    await _setting(db_session, ctx.id, "auto")
    entitled = _Backfill()
    result = await entitled.run(db_session, ctx.id)
    assert result.blocked is None and result.marked == 1


@pytest.mark.asyncio
async def test_the_lane_reads_fact_rows_only_while_off_and_marks_again_under_auto(db_session):
    """The real recall and ``attach_user_facts`` over Postgres rows (the
    store's search is the #3014 harness's stub): the filters the lane asks
    for and the row check are real."""
    owner, ws, ctx = await _scoped(db_session)
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    digest = embedded_text_digest(KNEE, KNEE_BODY)
    await _set_mark(db_session, note, value=True, digest=digest)
    fact = await _remember(db_session, owner, ws, ctx, "The user is vegetarian", "No meat.")

    ids, call = await _lane(db_session, owner, ws, ctx, [note, fact], gated=False)
    assert set(ids) == {note, fact}
    assert call["filters"] == {USER_FACTS_ARM_FILTER_KEY: [owner]}

    await _setting(db_session, ctx.id, "off")
    ids, call = await _lane(db_session, owner, ws, ctx, [note, fact], gated=False)
    assert ids == [fact]
    assert call["filters"] == {"type": "fact"}
    row = await _row(db_session, note)
    assert row.user_fact is True and row.user_fact_digest == digest

    await _setting(db_session, ctx.id, "auto")
    ids, call = await _lane(db_session, owner, ws, ctx, [note, fact], gated=False)
    assert set(ids) == {note, fact}
    assert call["filters"] == {USER_FACTS_ARM_FILTER_KEY: [owner]}
    assert await _ledger(db_session, owner) == []


_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}


async def _stored_setting(db, context_id: UUID) -> str:
    from sqlalchemy import select

    value = await db.scalar(
        select(ContextSearchConfig.user_fact_mark).where(
            ContextSearchConfig.context_id == context_id
        )
    )
    await db.commit()
    return value


@pytest.mark.asyncio
async def test_the_rest_routes_store_keep_and_do_not_reset_the_setting(db_session):
    """The REST PUT and reset through the real repository and permission
    service: the owner's ``off`` is stored, a PUT that omits the field keeps
    it, and a reset keeps it (the reset turns the lane off)."""
    from api.routes.context_search_config import (
        reset_context_search_config,
        update_context_search_config,
    )
    from models.schemas import ContextSearchConfigUpdate

    owner, _ws, ctx = await _scoped(db_session)
    user = {"user_id": owner}

    response = await update_context_search_config(
        ctx.id, ContextSearchConfigUpdate(**_BASE, user_fact_mark="off"), user, db=db_session
    )
    assert response.user_fact_mark == "off"
    assert await _stored_setting(db_session, ctx.id) == "off"

    response = await update_context_search_config(
        ctx.id, ContextSearchConfigUpdate(**{**_BASE, "fetch_factor": 4}), user, db=db_session
    )
    assert response.user_fact_mark == "off" and response.fetch_factor == 4
    assert await _stored_setting(db_session, ctx.id) == "off"

    response = await reset_context_search_config(ctx.id, user, db=db_session)
    assert response.user_fact_mark == "off"
    assert response.user_facts_lane is False
    assert await _stored_setting(db_session, ctx.id) == "off"
