"""#3068: the embedding pipeline starts the user-fact mark, and nothing the
mark does can fail or re-queue an embed.

The spawn sits after the success write; an exception raised there would reach
the pipeline's failure handler, whose fenced write matches no row for a
``success`` row and re-queues it (``_reconcile_after_lost_claim``). The spawn
has its own guard. Uses the scripted-session harness of
``test_embedding_mechanical_reembed``.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from tests.services.test_embedding_mechanical_reembed import (
    _compiled,
    _embed_svc,
    _memory,
    _run,
    _success_run,
)


@pytest.mark.asyncio
async def test_a_successful_embed_spawns_the_mark_for_its_row():
    memory = _memory(uuid4(), None)
    db = _success_run(memory)
    spawn = MagicMock()
    with patch("services.user_fact_mark.spawn_user_fact_mark", spawn):
        await _run(db, _embed_svc())
    spawn.assert_called_once_with(memory.id)


@pytest.mark.asyncio
async def test_a_spawn_that_raises_leaves_the_row_success_and_not_re_queued():
    memory = _memory(uuid4(), None)
    db = _success_run(memory)
    with patch(
        "services.user_fact_mark.spawn_user_fact_mark", MagicMock(side_effect=RuntimeError("x"))
    ):
        _, _, log = await _run(db, _embed_svc())
    sqls = [_compiled(s) for s in db.captured]
    # The success UPDATE is the last statement: no failure write, no re-queue.
    assert "'success'" in sqls[-1]
    assert not any("'pending'" in s or "'failed'" in s for s in sqls[1:])
    warned = [c for c in log.warning.call_args_list if c.args[0] == "user_fact_mark_spawn_failed"]
    assert len(warned) == 1
    assert not [c for c in log.info.call_args_list if c.args[0] == "embedding_claim_lost"]


@pytest.mark.asyncio
async def test_a_failed_embed_does_not_spawn_the_mark():
    from tests.services.test_embedding_mechanical_reembed import _claimed, _db, _row, _rowcount

    memory = _memory(uuid4(), None)
    db = _db(memory.id, [_claimed(memory.id), _row(memory), _rowcount(1)])
    spawn = MagicMock()
    with patch("services.user_fact_mark.spawn_user_fact_mark", spawn):
        await _run(db, _embed_svc(fail=True))
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_a_stored_turn_seeds_no_edges_and_is_still_marked():
    """#3091: a stored conversation turn gets no seed edges (and so no supersede
    detection, which runs inside the k-NN step); the mark still judges it."""
    from models.memory import TURN_SOURCE

    memory = _memory(uuid4(), None)
    memory.source = TURN_SOURCE
    db = _success_run(memory)
    spawn = MagicMock()
    with patch("services.user_fact_mark.spawn_user_fact_mark", spawn):
        knn, tags, _log = await _run(db, _embed_svc())
    knn.assert_not_called()
    tags.assert_not_called()
    spawn.assert_called_once_with(memory.id)


@pytest.mark.asyncio
async def test_a_curated_row_still_seeds_both_edge_kinds():
    memory = _memory(uuid4(), None)
    memory.source = "mcp_remember"
    db = _success_run(memory)
    with patch("services.user_fact_mark.spawn_user_fact_mark", MagicMock()):
        knn, tags, _log = await _run(db, _embed_svc())
    knn.assert_awaited_once()
    tags.assert_awaited_once()
