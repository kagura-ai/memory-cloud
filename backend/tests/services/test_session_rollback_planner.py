"""rollback_session's planner and executor without a database (#2044).

``plan_memory`` is a pure function of the session's events on one memory and
the memory's state; every row of the module's cause table is pinned here. The
executor tests pin the SAVEPOINT-per-item isolation and that a dry run never
locks, inserts or flushes. The SQL side runs on Postgres in
tests/integration/test_session_rollback_db.py.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import session_rollback as sr
from services.session_rollback import (
    ACTION_FORGET,
    ACTION_RESTORE,
    ACTION_SKIP,
    ACTION_UNFORGET,
    MemoryState,
    PlanItem,
    SessionEvent,
    combined_prior,
    plan_counts,
    plan_memory,
)

MID = uuid.uuid4()
ME = "me"


def ev(i: int, kind: str, version: int, prior: dict[str, Any] | None = None, actor: str = ME):
    return SessionEvent(
        id=i, memory_id=MID, kind=kind, version=version, prior=prior or {}, actor_user_id=actor
    )


LIVE = {"summary": "now", "tags": ["new"], "importance": 0.9}


def state(**kw: Any) -> MemoryState:
    return MemoryState(**{"exists": True, "current": LIVE, **kw})


@pytest.mark.parametrize(
    ("events", "st", "action", "cause"),
    [
        # created by the session
        ([ev(1, "created", 1)], state(version=1), ACTION_FORGET, None),
        (
            [ev(1, "created", 1), ev(2, "updated", 2, {"summary": "a"})],
            state(version=2),
            ACTION_FORGET,
            None,
        ),
        (
            [ev(1, "created", 1), ev(2, "forgotten", 1)],
            state(version=1, deleted=True, deleted_by=ME),
            ACTION_SKIP,
            "already_forgotten",
        ),
        (
            [ev(1, "created", 1)],
            state(version=1, deleted=True, deleted_by="sleep_maintenance"),
            ACTION_SKIP,
            "merged_by_sleep",
        ),
        (
            [ev(1, "created", 1)],
            state(version=1, deleted=True, deleted_by="sleep_consolidation"),
            ACTION_SKIP,
            "merged_by_sleep",
        ),
        # #3091: a stored turn the retention job removed is not the session's to restore
        (
            [ev(1, "created", 1)],
            state(version=1, deleted=True, deleted_by="system:turn-retention"),
            ACTION_SKIP,
            "deleted_by_other",
        ),
        # a version moved by someone else, or another writer's later event
        ([ev(1, "created", 1)], state(version=2), ACTION_SKIP, "modified_since"),
        (
            [ev(1, "created", 1)],
            state(version=1, foreign_after=True),
            ACTION_SKIP,
            "modified_since",
        ),
        # updated by the session
        ([ev(1, "updated", 3, {"summary": "before"})], state(version=3), ACTION_RESTORE, None),
        (
            [ev(1, "updated", 3, {"summary": "before"})],
            state(version=3, deleted=True, deleted_by="someone"),
            ACTION_SKIP,
            "deleted_by_other",
        ),
        (
            [ev(1, "updated", 3, {"summary": "now"})],
            state(version=3),
            ACTION_SKIP,
            "already_restored",
        ),  # changed and changed back: nothing to write
        # forgotten by the session
        (
            [ev(1, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by=ME),
            ACTION_UNFORGET,
            None,
        ),
        (
            [ev(1, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by="other"),
            ACTION_SKIP,
            "deleted_by_other",
        ),
        ([ev(1, "forgotten", 4)], state(version=4), ACTION_SKIP, "already_restored"),
        (
            [ev(1, "updated", 4, {"summary": "x"}), ev(2, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by=ME),
            ACTION_RESTORE,
            None,
        ),
        # never touched
        ([ev(1, "created", 1)], MemoryState(exists=False), ACTION_SKIP, "purged"),
        ([ev(1, "created", 1)], state(version=1, resource_row=True), ACTION_SKIP, "resource_row"),
        ([ev(1, "created", 1)], state(version=1, permitted=False), ACTION_SKIP, "not_permitted"),
        (
            [ev(1, "updated", 2, {"details": None, "erased": ["details"]})],
            state(version=2),
            ACTION_SKIP,
            "prior_erased",
        ),
        (
            # erasure stripped the details the session overwrote (both markers)
            [ev(1, "updated", 2, {"erased": ["details"], "scrubbed": ["details"]})],
            state(version=2),
            ACTION_SKIP,
            "prior_erased",
        ),
        (
            # v0.113.0 review F3: the author was erased, but the session
            # changed only the tags — their prior is intact
            [ev(1, "updated", 2, {"tags": ["old"], "scrubbed": ["details"]})],
            state(version=2),
            ACTION_RESTORE,
            None,
        ),
    ],
)
def test_plan_memory_cause_table(events, st, action, cause):
    item = plan_memory(events, st)
    assert (item.action, item.cause) == (action, cause)
    assert item.event_ids == tuple(e.id for e in events)
    assert cause is None or cause in sr.SKIP_CAUSES


def test_restore_takes_each_field_from_the_sessions_first_edit_of_it():
    events = [
        ev(1, "updated", 2, {"summary": "orig", "tags": ["orig"]}),
        ev(2, "updated", 3, {"summary": "mid", "importance": 0.1}),
        ev(3, "updated", 4, {"tags": ["mid"]}),
    ]
    item = plan_memory(events, state(version=4))
    assert item.action == ACTION_RESTORE and not item.unforget
    assert item.values == {"summary": "orig", "tags": ["orig"], "importance": 0.1}
    assert item.kind == "updated"
    # #2266: the lowest reverted version, stamped as ``restored_from``
    assert item.from_version == 2


def test_restore_after_forget_also_unforgets_the_sessions_tombstone():
    events = [ev(1, "updated", 2, {"summary": "orig"}), ev(2, "forgotten", 2)]
    item = plan_memory(events, state(version=2, deleted=True, deleted_by=ME))
    assert item.unforget and item.unforget_deleted_by == ME
    assert item.values == {"summary": "orig"}
    assert item.from_version == 2  # the forgotten event is no ``updated`` one
    assert item.as_dict() == {
        "memory_id": str(MID),
        "kind": "forgotten",
        "action": "restore",
        "fields": ["summary"],
        "unforget": True,
    }


@pytest.mark.parametrize(
    "middle", [[], [ev(2, "updated", 3, {"summary": "orig"})]], ids=["plain", "edited"]
)
def test_restored_then_forgotten_by_the_session_stays_deleted(middle):
    """The memory was deleted when the session began (#3216)."""
    version = 3 if middle else 2
    events = [ev(1, "restored", 2), *middle, ev(3, "forgotten", version)]
    item = plan_memory(events, state(version=version, deleted=True, deleted_by=ME))
    assert (item.action, item.cause) == (ACTION_SKIP, "already_forgotten")
    assert not item.unforget and item.event_ids == tuple(e.id for e in events)


def test_only_a_restore_of_values_carries_a_from_version():
    forget = plan_memory(
        [ev(1, "created", 1), ev(2, "updated", 2, {"summary": "a"})], state(version=2)
    )
    unforget = plan_memory([ev(1, "forgotten", 3)], state(version=3, deleted=True, deleted_by=ME))
    skip = plan_memory([ev(1, "updated", 3, {"summary": "b"})], state(version=4))
    assert (forget.action, unforget.action, skip.action) == (
        ACTION_FORGET,
        ACTION_UNFORGET,
        ACTION_SKIP,
    )
    assert (forget.from_version, unforget.from_version, skip.from_version) == (None, None, None)


def test_combined_prior_keeps_null_and_ignores_marker_keys():
    values, erased = combined_prior(
        [ev(1, "updated", 2, {"details": None, "context_summary": None})]
    )
    assert values == {"context_summary": None, "details": None} and not erased
    values, erased = combined_prior([ev(1, "updated", 2, {"erased": ["details"], "type": "a"})])
    assert values == {"type": "a"} and erased
    # A field lost in a LATER edit is still restorable from the first one.
    values, erased = combined_prior(
        [ev(1, "updated", 2, {"details": {"k": 1}}), ev(2, "updated", 3, {"erased": ["details"]})]
    )
    assert values == {"details": {"k": 1}} and not erased


def test_a_per_key_stripped_prior_is_restored_as_it_is():
    """#2275: erasure removed only the erased member's keys from the
    session's prior: the rest is put back (no ``prior_erased`` skip)."""
    values, erased = combined_prior([ev(1, "updated", 2, {"details": {"a": 1}})])
    assert values == {"details": {"a": 1}} and not erased
    item = plan_memory(
        [ev(1, "updated", 2, {"details": {"a": 1}})],
        state(version=2, current={"details": {"a": 2, "s": 2}}),
    )
    assert (item.action, item.values) == (ACTION_RESTORE, {"details": {"a": 1}})


def test_scrubbed_blocks_only_a_field_the_event_changed():
    """v0.113.0 review F3: ``scrubbed`` (the live details of an erased author's
    memory are gone) is on every updated event of the memory; it must not stop
    a restore of fields whose prior is intact."""
    values, erased = combined_prior(
        [
            ev(1, "updated", 2, {"tags": ["orig"], "scrubbed": ["details"]}),
            ev(2, "updated", 3, {"importance": 0.2, "scrubbed": ["details"]}),
        ]
    )
    assert values == {"tags": ["orig"], "importance": 0.2} and not erased
    item = plan_memory(
        [ev(1, "updated", 2, {"tags": ["orig"], "scrubbed": ["details"]})],
        state(version=2, current={"tags": ["mine"]}),
    )
    assert (item.action, item.values) == (ACTION_RESTORE, {"tags": ["orig"]})


def test_tags_null_and_empty_are_the_same_value():
    item = plan_memory(
        [ev(1, "updated", 2, {"tags": None})], state(version=2, current={"tags": []})
    )
    assert (item.action, item.cause) == (ACTION_SKIP, "already_restored")


def test_plan_counts():
    items = [
        PlanItem(MID, "created", ACTION_FORGET),
        PlanItem(MID, "updated", ACTION_RESTORE),
        PlanItem(MID, "forgotten", ACTION_UNFORGET),
        PlanItem(MID, "created", ACTION_SKIP, cause="purged"),
        PlanItem(MID, "created", ACTION_SKIP, cause="purged"),
        PlanItem(MID, "forgotten", sr.ACTION_BLOCKED, cause="memory_limit"),
    ]
    assert plan_counts(items) == {
        "forget": 1,
        "restore": 1,
        "unforget": 1,
        "skip": 2,
        "blocked": 1,
    }


def test_memory_limit_is_not_a_skip_cause():
    assert sr.CAUSE_MEMORY_LIMIT == "memory_limit"
    assert sr.CAUSE_MEMORY_LIMIT not in sr.SKIP_CAUSES


# ---------------------------------------------------------------- executor


def _db() -> MagicMock:
    db = MagicMock()
    db.execute = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    @asynccontextmanager
    async def nested():
        yield

    db.begin_nested = MagicMock(side_effect=lambda: nested())
    return db


def _executor(db: MagicMock, memories: dict[uuid.UUID, Any]) -> Any:
    with patch("services.memory_service.MemoryService", MagicMock()):
        return sr._Executor(
            db,
            scope=sr.SessionScope(uuid.uuid4(), "s", None),
            workspace_id=uuid.uuid4(),
            requested_by=ME,
            rollback_id=7,
            memories=memories,
            classify=lambda exc: "service_unavailable",
            new_correlation_id=lambda: "cid-1",
        )


@pytest.mark.asyncio
async def test_a_failing_item_is_isolated_and_left_for_the_next_call():
    db = _db()
    good, bad = uuid.uuid4(), uuid.uuid4()
    executor = _executor(db, {})
    seen: list[uuid.UUID] = []

    async def restore(items: list[PlanItem]) -> None:
        seen.append(items[0].memory_id)
        if items[0].memory_id == bad:
            raise ConnectionError("down")
        executor.summary["updated_restored"] += 1

    executor._restore = restore  # type: ignore[method-assign]
    marked: list[list[int]] = []

    async def mark(_db: Any, ids: list[int], rollback_id: int) -> None:
        assert rollback_id == 7
        marked.append(list(ids))

    with patch.object(sr, "_mark_handled", mark):
        await executor.run(
            [
                PlanItem(bad, "updated", ACTION_RESTORE, values={"summary": "x"}, event_ids=(1,)),
                PlanItem(good, "updated", ACTION_RESTORE, values={"summary": "y"}, event_ids=(2,)),
                PlanItem(uuid.uuid4(), "created", ACTION_SKIP, cause="purged", event_ids=(3,)),
            ]
        )
    assert seen == [bad, good]  # the failure did not stop the run
    assert executor.summary["failed"] == 1 and executor.summary["updated_restored"] == 1
    assert executor.summary["skipped"] == 1
    assert executor.summary["errors"] == [
        f"Memory {bad} (restore) failed: service_unavailable (correlation_id cid-1)"
    ]
    assert executor.correlation_id == "cid-1"
    # The skipped and the good item are handled; the failed one is not, so the
    # next call plans it again.
    assert sorted(i for ids in marked for i in ids) == [2, 3]
    assert executor.failed_events == 1
    assert executor.restored_ids == [good]
    assert db.begin_nested.call_count == 2  # one SAVEPOINT per item


@pytest.mark.asyncio
async def test_forgets_go_in_chunks_each_in_its_own_savepoint():
    db = _db()
    executor = _executor(db, {})
    chunks: list[int] = []

    async def forget(items: list[PlanItem]) -> None:
        chunks.append(len(items))

    executor._forget_chunk = forget  # type: ignore[method-assign]
    executor._collection = AsyncMock(return_value="coll")  # type: ignore[method-assign]
    items = [
        PlanItem(uuid.uuid4(), "created", ACTION_FORGET, event_ids=(i,))
        for i in range(sr.FORGET_CHUNK + 5)
    ]
    with patch.object(sr, "_mark_handled", AsyncMock()):
        await executor.run(items)
    assert chunks == [sr.FORGET_CHUNK, 5]
    assert db.begin_nested.call_count == 2


@pytest.mark.asyncio
async def test_a_dry_run_locks_nothing_and_writes_nothing():
    db = _db()
    batch = sr._Batch(
        items=[PlanItem(MID, "created", ACTION_FORGET, event_ids=(1,))],
        memories={},
        events=1,
        remaining=0,
    )
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: None))
    with (
        patch.object(sr, "_scope_exists", AsyncMock(return_value=True)),
        patch.object(sr, "_read_batch", AsyncMock(return_value=batch)) as read,
        patch.object(sr, "_lock_scope", AsyncMock()) as lock,
    ):
        result = await sr.rollback_session(
            db,
            scope=sr.SessionScope(uuid.uuid4(), "s", None),
            workspace_id=uuid.uuid4(),
            requested_by=ME,
            dry_run=True,
            classify=lambda e: "x",
            new_correlation_id=lambda: "c",
        )
    assert result.dry_run and result.items == batch.items and result.rollback_id is None
    lock.assert_not_awaited()
    assert read.await_args.kwargs["lock"] is False
    db.add.assert_not_called()
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unknown_session_is_not_found_before_anything_else():
    db = _db()
    with patch.object(sr, "_scope_exists", AsyncMock(return_value=False)):
        with pytest.raises(sr.SessionNotFoundError):
            await sr.rollback_session(
                db,
                scope=sr.SessionScope(uuid.uuid4(), "s", sr.SessionPrincipal(ME, None)),
                workspace_id=uuid.uuid4(),
                requested_by=ME,
                dry_run=True,
                classify=lambda e: "x",
                new_correlation_id=lambda: "c",
            )


def _empty_batch() -> Any:
    return sr._Batch(items=[], memories={}, events=0, remaining=0)


async def _run(db: MagicMock, record: Any, batch: Any, *, dry_run: bool = False) -> Any:
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: record))
    with (
        patch.object(sr, "_scope_exists", AsyncMock(return_value=True)),
        patch.object(sr, "_lock_scope", AsyncMock()),
        patch.object(sr, "_read_batch", AsyncMock(return_value=batch)),
    ):
        return await sr.rollback_session(
            db,
            scope=sr.SessionScope(uuid.uuid4(), "s", None),
            workspace_id=uuid.uuid4(),
            requested_by=ME,
            dry_run=dry_run,
            classify=lambda e: "x",
            new_correlation_id=lambda: "c",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_completed_rollback_with_nothing_new_refuses_the_next_call(dry_run):
    record = MagicMock(id=11, status="completed")
    with pytest.raises(sr.AlreadyRolledBackError) as refused:
        await _run(_db(), record, _empty_batch(), dry_run=dry_run)
    assert (refused.value.rollback_id, refused.value.status) == (11, "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "partial", "in_progress"])
async def test_new_or_failed_events_reopen_the_rollback(status):
    """A completed rollback whose session wrote again, and a partial one
    whose failed items wait, are continued — under the same record."""
    record = MagicMock(id=11, status=status, summary={"failed": 1, "calls": 1})
    batch = sr._Batch(
        items=[PlanItem(MID, "created", ACTION_FORGET, event_ids=(5,))],
        memories={},
        events=1,
        remaining=0,
    )
    executor = MagicMock(
        run=AsyncMock(),
        summary=sr._empty_summary(),
        failed_events=0,
        correlation_id=None,
        reembed_ids=[],
        restored_ids=[],
        forgotten_ids=[MID],
        forgotten_points=[str(MID)],
        collection="coll",
    )
    executor.summary["forgotten"] = 1
    with patch.object(sr, "_Executor", MagicMock(return_value=executor)):
        result = await _run(_db(), record, batch)
    assert result.rollback_id == 11 and record.status == "completed"
    assert result.totals["calls"] == 2 and result.totals["failed"] == 1
    assert result.forgotten_points == [str(MID)] and result.audit is not None


@pytest.mark.asyncio
async def test_failed_items_keep_the_rollback_open_as_partial():
    record = MagicMock(id=3, status="in_progress", summary={})
    batch = sr._Batch(
        items=[PlanItem(MID, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(1, 2))],
        memories={},
        events=2,
        remaining=4,
    )
    executor = MagicMock(
        run=AsyncMock(),
        summary={**sr._empty_summary(), "failed": 1},
        failed_events=2,
        correlation_id="cid",
        reembed_ids=[],
        restored_ids=[],
        forgotten_ids=[],
        forgotten_points=[],
        collection=None,
    )
    with patch.object(sr, "_Executor", MagicMock(return_value=executor)):
        result = await _run(_db(), record, batch)
    assert record.status == "partial"
    assert (result.remaining, result.events) == (6, 0)


@asynccontextmanager
async def _lock_free(self: Any, point_deletes: list[Any]) -> Any:
    """forget's post-commit lock and live-owner look: free, nothing owned."""
    yield list(point_deletes)


def _forgot(deleted: list[uuid.UUID]) -> sr.RollbackResult:
    return sr.RollbackResult(
        dry_run=False,
        items=[],
        events=3,
        remaining=0,
        rollback_id=4,
        restored_ids=[MID],
        forgotten_ids=deleted,
        forgotten_points=[(mid, mid, "coll") for mid in deleted],
        collection="coll",
        audit=(uuid.uuid4(), ME, uuid.uuid4()),
    )


@pytest.mark.asyncio
async def test_finish_deletes_points_and_audits_after_the_commit():
    from services.memory_service import MemoryService

    deleted = [uuid.uuid4(), uuid.uuid4()]
    with (
        patch.object(MemoryService, "_points_free_to_delete", _lock_free),
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()) as points,
        patch("db.qdrant.delete_chunk_points", AsyncMock()) as chunks,
        patch("services.memory_access_event_writer.emit_memory_access_event", AsyncMock()) as emit,
    ):
        await sr.finish(_forgot(deleted), MagicMock())
    # #2480: forget's post-commit step — one point and one chunk request per
    # collection, under the point-writer lock.
    points.assert_awaited_once_with([str(m) for m in deleted], "coll")
    chunks.assert_awaited_once_with(deleted, "coll")
    calls = {c.kwargs["operation"]: c.kwargs for c in emit.await_args_list}
    assert calls["forget"]["result_count"] == 2
    assert calls["forget"]["extra_metadata"]["memory_ids"] == [str(m) for m in deleted]
    assert calls["update"]["memory_id"] == MID
    assert calls["update"]["extra_metadata"] == {"rollback_id": 4}


@pytest.mark.asyncio
async def test_a_failed_vector_delete_in_finish_does_not_raise():
    """The rows are committed tombstones; their queue rows get the points
    deleted by the drain (#2476)."""
    from services.memory_service import MemoryService

    deleted = [uuid.uuid4()]
    with (
        patch.object(MemoryService, "_points_free_to_delete", _lock_free),
        patch(
            "db.qdrant.delete_points_from_qdrant", AsyncMock(side_effect=OSError("down"))
        ) as points,
        patch("db.qdrant.delete_chunk_points", AsyncMock()),
        patch("services.memory_access_event_writer.emit_memory_access_event", AsyncMock()) as emit,
    ):
        await sr.finish(_forgot(deleted), MagicMock())
    points.assert_awaited_once()
    assert {c.kwargs["operation"] for c in emit.await_args_list} == {"forget", "update"}


@pytest.mark.asyncio
async def test_finish_without_forgotten_points_takes_no_lock():
    from services.memory_service import MemoryService

    with (
        patch.object(MemoryService, "delete_forgotten_points", AsyncMock()) as deleting,
        patch("services.memory_access_event_writer.emit_memory_access_event", AsyncMock()),
    ):
        await sr.finish(_forgot([]), MagicMock())
    deleting.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_forget_chunk_queues_its_points_inside_its_savepoint():
    """#2480: the queue rows go with the chunk's SAVEPOINT, so a chunk rolled
    back takes them with it, and what finish() cannot delete the drain does."""
    db = _db()
    order: list[Any] = []

    @asynccontextmanager
    async def nested() -> Any:
        order.append("savepoint")
        yield
        order.append("released")

    db.begin_nested = MagicMock(side_effect=lambda: nested())
    executor = _executor(db, {})
    executor._collection = AsyncMock(return_value="coll")  # type: ignore[method-assign]
    ids = [uuid.uuid4(), uuid.uuid4()]
    executor.service._soft_delete_chunk = AsyncMock(return_value=(ids, [(m, m) for m in ids]))

    async def queue(_db: Any, entries: list[Any]) -> None:
        order.append(("queue", *entries))

    with (
        patch("services.deferred_point_deletes.queue_point_deletes", AsyncMock(side_effect=queue)),
        patch.object(sr, "_mark_handled", AsyncMock()),
    ):
        await executor.run([PlanItem(m, "created", ACTION_FORGET, event_ids=(1,)) for m in ids])
    assert order == ["savepoint", ("queue", *((m, m, "coll") for m in ids)), "released"]
    assert executor.forgotten_points == [(m, m, "coll") for m in ids]
    assert executor.forgotten_ids == ids
    assert executor.summary["forgotten"] == 2


@pytest.mark.asyncio
async def test_a_forget_chunk_whose_savepoint_rolls_back_forgets_nothing():
    """#2480: the chunk's rows are live again, so finish() must not delete
    their points, and the call does not count them as forgotten."""
    db = _db()
    executor = _executor(db, {})
    executor._collection = AsyncMock(return_value="coll")  # type: ignore[method-assign]
    ids = [uuid.uuid4()]
    executor.service._soft_delete_chunk = AsyncMock(return_value=(ids, [(m, m) for m in ids]))

    async def mark(_db: Any, event_ids: list[int], rollback_id: int) -> None:
        if event_ids:  # the chunk's events, inside its SAVEPOINT
            raise RuntimeError("db")

    with (
        patch("services.deferred_point_deletes.queue_point_deletes", AsyncMock()),
        patch.object(sr, "_mark_handled", mark),
    ):
        await executor.run([PlanItem(ids[0], "created", ACTION_FORGET, event_ids=(1,))])
    assert executor.forgotten_points == []
    assert executor.forgotten_ids == []
    assert executor.summary["forgotten"] == 0
    assert executor.summary["failed"] == 1


def test_principal_predicates_compile_index_friendly():
    from sqlalchemy.dialects import postgresql

    def sql(scope: sr.SessionScope) -> str:
        from sqlalchemy import and_

        return str(
            and_(*sr._api_event_predicates(scope)).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )

    ctx = uuid.uuid4()
    agent = uuid.uuid4()
    user = sql(sr.SessionScope(ctx, "s", sr.SessionPrincipal("u1", None)))
    assert "memory_revisions.actor_user_id = 'u1'" in user
    assert "memory_revisions.agent_id IS NULL" in user
    assert "memory_revisions.writer = 'api'" in user
    bound = sql(sr.SessionScope(ctx, "s", sr.SessionPrincipal("u1", agent)))
    assert "memory_revisions.agent_id = " in bound
    owner = sql(sr.SessionScope(ctx, "s", None))
    assert "actor_user_id" not in owner and "agent_id" not in owner
    assert "memory_revisions.session_id = 's'" in owner


# --------------------------------------------------------------- #2121 window


T0 = datetime(2026, 10, 19, 10, 0, 0)
T1 = T0 + timedelta(hours=1)


def _window(principal: Any = None, **kw: Any) -> sr.SessionScope:
    return sr.SessionScope(
        uuid.uuid4(),
        None,
        principal if principal is not None else sr.SessionPrincipal("u1", None),
        since=kw.pop("since", T0),
        until=kw.pop("until", T1),
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"session_id": "s", "since": T0, "until": T1},  # both modes
        {"session_id": None},  # neither
        {"session_id": "s", "until": T1},  # until without since
        {"session_id": None, "since": T0},  # since without until
        {"session_id": None, "since": T1, "until": T0},  # until before since
        {"session_id": None, "since": T0, "until": T0},  # empty window
    ],
)
def test_scope_takes_exactly_one_well_formed_mode(kwargs):
    with pytest.raises(ValueError):
        sr.SessionScope(
            context_id=uuid.uuid4(), principal=sr.SessionPrincipal("u1", None), **kwargs
        )


def test_a_window_is_never_the_owner_scope():
    with pytest.raises(ValueError, match="own principal"):
        sr.SessionScope(uuid.uuid4(), None, None, since=T0, until=T1)
    assert _window().window is True
    assert sr.SessionScope(uuid.uuid4(), "s", None).window is False


def _sql(clause: Any) -> str:
    from sqlalchemy.dialects import postgresql

    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_window_predicates_compile_index_friendly():
    from sqlalchemy import and_

    user = _sql(and_(*sr._api_event_predicates(_window())))
    assert "memory_revisions.actor_user_id = 'u1'" in user
    assert "memory_revisions.agent_id IS NULL" in user
    assert "memory_revisions.at >= '2026-10-19 10:00:00'" in user
    assert "memory_revisions.at < '2026-10-19 11:00:00'" in user
    assert "memory_revisions.writer = 'api'" in user
    assert "session_id" not in user  # any session or none
    agent = uuid.uuid4()
    bound = _sql(and_(*sr._api_event_predicates(_window(sr.SessionPrincipal("u1", agent)))))
    assert f"memory_revisions.agent_id = '{agent}'" in bound


def test_window_foreign_predicate_is_the_null_safe_negation():
    foreign = _sql(sr._foreign_predicate(_window()))
    for term in (
        "memory_revisions.actor_user_id != 'u1'",
        "memory_revisions.agent_id IS DISTINCT FROM NULL",
        "memory_revisions.writer != 'api'",
        "memory_revisions.at < '2026-10-19 10:00:00'",
        "memory_revisions.at >= '2026-10-19 11:00:00'",
    ):
        assert term in foreign, term
    assert " OR " in foreign and "session_id" not in foreign
    # An agent principal counts the user's own unbound writes as foreign.
    agent = uuid.uuid4()
    bound = _sql(sr._foreign_predicate(_window(sr.SessionPrincipal("u1", agent))))
    assert f"memory_revisions.agent_id IS DISTINCT FROM '{agent}'" in bound


def test_window_record_key_and_lock_are_the_principals():
    from sqlalchemy import and_

    agent = uuid.uuid4()
    scope = _window(sr.SessionPrincipal("u1", agent))
    target = _sql(and_(*sr._target_predicates(scope)))
    assert "memory_session_rollbacks.session_id IS NULL" in target
    assert "memory_session_rollbacks.principal_user_id = 'u1'" in target
    assert f"memory_session_rollbacks.agent_id = '{agent}'" in target
    assert "memory_session_rollbacks.window_since = '2026-10-19 10:00:00'" in target
    assert "memory_session_rollbacks.window_until = '2026-10-19 11:00:00'" in target
    assert sr._lock_key(scope) == f"session_rollback:{scope.context_id}:principal:u1:{agent}"
    assert sr._lock_key(_window()).endswith(":principal:u1:-")
    # Overlapping windows of one principal share the lock; a session does not.
    assert (
        sr._lock_key(_window(until=T1 + timedelta(hours=1))).split(":", 2)[2]
        == (sr._lock_key(_window()).split(":", 2)[2])
    )
    session = sr.SessionScope(scope.context_id, "s", sr.SessionPrincipal("u1", agent))
    assert sr._lock_key(session) == f"session_rollback:{scope.context_id}:s"
    assert "window_since" not in _sql(and_(*sr._target_predicates(session)))


@pytest.mark.asyncio
async def test_a_window_without_writes_raises_no_writes_in_window():
    db = _db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: None))  # no record
    with patch.object(sr, "_scope_exists", AsyncMock(return_value=False)):
        with pytest.raises(sr.NoWritesInWindowError):
            await sr.rollback_session(
                db,
                scope=_window(),
                workspace_id=uuid.uuid4(),
                requested_by="u1",
                dry_run=True,
                classify=lambda e: "x",
                new_correlation_id=lambda: "c",
            )


def test_the_window_cap_is_seven_days():
    assert timedelta(days=7) == sr.MAX_ROLLBACK_WINDOW


def test_unforgets_beyond_the_per_call_cap_wait_for_the_next_call():
    items = [
        PlanItem(uuid.uuid4(), "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(i,))
        for i in range(3)
    ] + [PlanItem(uuid.uuid4(), "created", ACTION_FORGET, event_ids=(9,))]
    with patch.object(sr, "MAX_UNFORGETS_PER_CALL", 2):
        kept = sr._defer_extra_unforgets(items, {})
    assert kept == [items[0], items[1], items[3]]


def test_stored_turn_unforgets_are_kept_ahead_of_curated_ones_under_the_cap():
    """A curated un-forget may be refused by the memory limit; a stored turn
    cannot, so it never waits behind one in plan order (#3223)."""
    from types import SimpleNamespace

    from models.memory import TURN_SOURCE

    curated = [
        PlanItem(uuid.uuid4(), "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(i,))
        for i in range(2)
    ]
    turn = PlanItem(uuid.uuid4(), "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(5,))
    items = [*curated, turn]
    memories = {
        curated[0].memory_id: SimpleNamespace(source=None),
        curated[1].memory_id: SimpleNamespace(source=None),
        turn.memory_id: SimpleNamespace(source=TURN_SOURCE),
    }
    with patch.object(sr, "MAX_UNFORGETS_PER_CALL", 2):
        kept = sr._defer_extra_unforgets(items, memories)
    assert kept == [curated[0], turn]  # plan order kept among the chosen


@pytest.mark.asyncio
async def test_finish_reembeds_one_after_another_and_survives_a_failure():
    import asyncio

    order: list[uuid.UUID] = []
    ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]

    async def embed(memory_id: uuid.UUID) -> None:
        order.append(memory_id)
        if memory_id == ids[0]:
            raise RuntimeError("provider down")

    result = sr.RollbackResult(dry_run=False, items=[], events=0, remaining=0, reembed_ids=ids)
    with patch("services.memory_service.process_pending_embedding", embed):
        await sr.finish(result)
        for _ in range(10):
            await asyncio.sleep(0)
    assert order == ids


# ------------------------------------------- v0.113.0 review: F1 / F2


@pytest.mark.asyncio
async def test_a_spent_time_budget_defers_the_rest_to_the_next_call():
    """F2: once the budget is spent no further item starts; the first always
    runs (each call progresses) and the rest stay unhandled."""
    import time

    db = _db()
    executor = _executor(db, {})
    executor.deadline = time.monotonic() - 1  # already spent
    ran: list[uuid.UUID] = []

    async def restore(items: list[PlanItem]) -> None:
        ran.append(items[0].memory_id)

    executor._restore = restore  # type: ignore[method-assign]
    items = [
        PlanItem(uuid.uuid4(), "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(i,))
        for i in range(3)
    ] + [PlanItem(uuid.uuid4(), "created", ACTION_SKIP, cause="purged", event_ids=(9,))]
    marked: list[int] = []

    async def mark(_db: Any, ids: list[int], _rid: int) -> None:
        marked.extend(ids)

    with patch.object(sr, "_mark_handled", mark):
        await executor.run(items)
    assert ran == [items[0].memory_id]
    assert executor.deferred == items[1:3]
    assert sorted(marked) == [0, 9]  # the skip and the one item that ran


# ------------------------------------------- #2157: point-writer lock once


@pytest.mark.asyncio
async def test_run_takes_the_point_writer_lock_once_before_the_first_item_when_an_item_unforgets():
    """#2157: the lock is taken in the outer transaction before the first
    SAVEPOINT, so a failed item's ROLLBACK TO SAVEPOINT cannot release it and
    the next item does not take it again."""
    db = _db()
    executor = _executor(db, {})
    order: list[str] = []
    items = [
        PlanItem(uuid.uuid4(), "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(i,))
        for i in range(2)
    ]

    async def restore(unit: list[PlanItem]) -> None:
        order.append("restore")
        if unit[0] is items[0]:
            raise ConnectionError("vector store down")

    executor._restore = restore  # type: ignore[method-assign]
    lock = AsyncMock(side_effect=lambda _db: order.append("lock"))
    with patch("db.point_writer_lock.hold_point_writer_lock", lock):
        await executor.run(items)
    assert order == ["lock", "restore", "restore"]
    lock.assert_awaited_once_with(db)
    assert db.begin_nested.call_count == 2
    assert executor.summary["failed"] == 1


@pytest.mark.asyncio
async def test_run_resolves_the_forget_collection_after_the_point_writer_lock():
    """#2157: with an un-forget in the batch, the forgets' collection is read
    under the lock too, so a switch cannot commit a new route in between."""
    db = _db()
    executor = _executor(db, {})
    order: list[str] = []

    async def collection() -> str:
        order.append("collection")
        return "collection"

    async def work(unit: list[PlanItem]) -> None:
        order.append(unit[0].action)

    executor._collection = collection  # type: ignore[method-assign]
    executor._forget_chunk = work  # type: ignore[method-assign]
    executor._restore = work  # type: ignore[method-assign]
    items = [
        PlanItem(uuid.uuid4(), "created", ACTION_FORGET, event_ids=(1,)),
        PlanItem(uuid.uuid4(), "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(2,)),
    ]
    lock = AsyncMock(side_effect=lambda _db: order.append("lock"))
    with patch("db.point_writer_lock.hold_point_writer_lock", lock):
        await executor.run(items)
    assert order == ["lock", "collection", ACTION_FORGET, ACTION_UNFORGET]


@pytest.mark.asyncio
async def test_run_does_not_take_the_point_writer_lock_without_an_unforget():
    db = _db()
    executor = _executor(db, {})
    restored: list[PlanItem] = []
    forgotten: list[PlanItem] = []

    async def restore(unit: list[PlanItem]) -> None:
        restored.extend(unit)

    async def forget_chunk(unit: list[PlanItem]) -> None:
        forgotten.extend(unit)

    executor._restore = restore  # type: ignore[method-assign]
    executor._forget_chunk = forget_chunk  # type: ignore[method-assign]
    executor._collection = AsyncMock(return_value="collection")  # type: ignore[method-assign]
    items = [
        PlanItem(uuid.uuid4(), "updated", ACTION_RESTORE, values={"summary": "x"}, event_ids=(1,)),
        PlanItem(uuid.uuid4(), "created", ACTION_FORGET, event_ids=(2,)),
    ]
    lock = AsyncMock()
    with patch("db.point_writer_lock.hold_point_writer_lock", lock):
        await executor.run(items)
    lock.assert_not_awaited()
    assert restored == items[:1] and forgotten == items[1:]


@pytest.mark.asyncio
async def test_deferred_items_remain_and_keep_the_rollback_in_progress():
    record = MagicMock(id=3, status="in_progress", summary={})
    done, later = uuid.uuid4(), uuid.uuid4()
    batch = sr._Batch(
        items=[
            PlanItem(done, "created", ACTION_FORGET, event_ids=(1,)),
            PlanItem(later, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(2, 3)),
        ],
        memories={},
        events=3,
        remaining=0,
    )
    executor = MagicMock(
        run=AsyncMock(),
        summary=sr._empty_summary(),
        failed_events=0,
        correlation_id=None,
        reembed_ids=[],
        restored_ids=[],
        forgotten_ids=[done],
        forgotten_points=[],
        collection="coll",
        payload_syncs=[],
        deferred=[batch.items[1]],
    )
    with patch.object(sr, "_Executor", MagicMock(return_value=executor)):
        result = await _run(_db(), record, batch)
    assert (result.status, result.events, result.remaining) == ("in_progress", 1, 2)
    assert [i.memory_id for i in result.items] == [done]


def _restored_memory() -> Any:
    from types import SimpleNamespace

    from utils.datetime import utcnow

    memory_id = uuid.uuid4()
    return SimpleNamespace(
        id=memory_id,
        point_id=memory_id,  # an API-written row's point is its own id (#2100)
        summary="s",
        context_summary=None,
        content="c",
        details=None,
        type="note",
        importance=0.9,
        tags=["session"],
        version=2,
        updated_at=utcnow(),
        embedding_status="success",
        context_id=uuid.uuid4(),
        agent_id=None,
        session_id=None,
    )


@pytest.mark.asyncio
async def test_a_metadata_restore_patches_the_payload_only_after_the_commit():
    """F1: the restore queues the payload patch; nothing reaches the vector
    store inside the transaction, and a failed item queues nothing."""
    db = _db()
    good, bad = _restored_memory(), _restored_memory()
    executor = _executor(db, {good.id: good, bad.id: bad})
    executor._collection = AsyncMock(return_value="coll")  # type: ignore[method-assign]
    items = [
        PlanItem(
            m.id,
            "updated",
            ACTION_RESTORE,
            values={"tags": ["orig"], "importance": 0.5},
            event_ids=(n,),
        )
        for n, m in enumerate((good, bad), start=1)
    ]

    async def mark(_db: Any, ids: list[int], _rid: int) -> None:
        if ids == [2]:
            raise ConnectionError("lost")

    with (
        patch("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()) as qdrant,
        patch("services.content_chunk_writer.chunk_cascade_needed", AsyncMock(return_value=True)),
        patch.object(sr, "record_edit", MagicMock()),
        patch.object(sr, "_mark_handled", mark),
    ):
        await executor.run(items)
    qdrant.assert_not_awaited()
    (sync,) = executor.payload_syncs
    assert sync.memory_id == good.id and sync.collection == "coll" and sync.cascade_chunks
    assert sync.updates["tags"] == ["orig"] and sync.updates["importance"] == 0.5
    assert "updated_at" in sync.updates and "type" not in sync.updates
    assert sync.fields == ("importance", "tags")


@pytest.mark.asyncio
async def test_finish_applies_payload_syncs_and_survives_a_failure():
    first, second = uuid.uuid4(), uuid.uuid4()
    syncs = [
        sr.PayloadSync(
            m, "coll", ("tags",), {"tags": ["a"]}, ("location",) if m == first else (), False
        )
        for m in (first, second)
    ]
    result = sr.RollbackResult(dry_run=False, items=[], events=0, remaining=0, payload_syncs=syncs)
    calls: list[dict[str, Any]] = []

    async def patch_payload(**kwargs: Any) -> None:
        calls.append(kwargs)
        if kwargs["memory_id"] == first:
            raise OSError("vector store down")

    with patch("db.qdrant.update_memory_payload_in_qdrant", patch_payload):
        await sr.finish(result)  # a failed patch does not raise
    assert [c["memory_id"] for c in calls] == [first, second]
    assert calls[0]["delete_keys"] == ["location"] and calls[1]["delete_keys"] is None
    assert calls[1]["collection_name"] == "coll" and calls[1]["cascade_chunks"] is False


# ----------------------------------------------------- #2114 linked identities


LINKED = frozenset({"u1", "u2"})


def _linked(own: str = "u1", agent: uuid.UUID | None = None) -> sr.SessionPrincipal:
    return sr.SessionPrincipal(own, agent, LINKED)


def test_a_linked_principal_addresses_every_sub_of_its_set():
    from sqlalchemy import and_

    session = _sql(and_(*sr._api_event_predicates(sr.SessionScope(uuid.uuid4(), "s", _linked()))))
    assert "memory_revisions.actor_user_id IN ('u1', 'u2')" in session
    assert "memory_revisions.agent_id IS NULL" in session
    window = _sql(and_(*sr._api_event_predicates(_window(_linked()))))
    assert "memory_revisions.actor_user_id IN ('u1', 'u2')" in window
    # The agent part never widens.
    agent = uuid.uuid4()
    bound = _sql(and_(*sr._api_event_predicates(_window(_linked(agent=agent)))))
    assert "memory_revisions.actor_user_id IN ('u1', 'u2')" in bound
    assert f"memory_revisions.agent_id = '{agent}'" in bound


def test_a_linked_principals_foreign_predicate_is_not_in_the_set():
    window = _sql(sr._foreign_predicate(_window(_linked())))
    assert "memory_revisions.actor_user_id NOT IN ('u1', 'u2')" in window
    session = _sql(sr._foreign_predicate(sr.SessionScope(uuid.uuid4(), "s", _linked())))
    assert "memory_revisions.actor_user_id NOT IN ('u1', 'u2')" in session


def test_a_linked_principal_reads_the_records_of_its_set():
    from sqlalchemy import and_

    target = _sql(and_(*sr._target_predicates(_window(_linked()))))
    assert "memory_session_rollbacks.principal_user_id IN ('u1', 'u2')" in target
    record = _sql(and_(*sr._record_principal_predicates(uuid.uuid4(), _linked())))
    assert "memory_session_rollbacks.principal_user_id IN ('u1', 'u2')" in record
    owner = _sql(and_(*sr._record_principal_predicates(uuid.uuid4(), None)))
    assert "memory_session_rollbacks.principal_user_id IS NULL" in owner


def test_linked_callers_share_one_window_lock():
    ctx = uuid.uuid4()
    agent = uuid.uuid4()
    assert sr._window_lock_key(ctx, _linked("u1")) == sr._window_lock_key(ctx, _linked("u2"))
    assert sr._window_lock_key(ctx, _linked("u2")) == f"session_rollback:{ctx}:principal:u1:-"
    # Another agent of the same set is another lock.
    assert sr._window_lock_key(ctx, _linked("u2", agent)) != sr._window_lock_key(ctx, _linked("u2"))
    # Unlinked: the own sub, as before.
    assert sr._window_lock_key(ctx, sr.SessionPrincipal("u2", None)).endswith(":principal:u2:-")


@pytest.mark.asyncio
async def test_addressable_principal_widens_to_the_link_set_but_not_for_an_owner():
    from auth.agent_scope import AgentScope, set_agent_scope
    from auth.workspace_roles import ContextRole

    linked = AsyncMock(return_value=LINKED)
    with patch("services.identity_link_service.linked_user_ids", linked):
        assert await sr.addressable_principal(MagicMock(), "u1", ContextRole.OWNER) is None
        assert await sr.addressable_principal(MagicMock(), "u1", ContextRole.EDITOR) == _linked()
        agent = uuid.uuid4()
        set_agent_scope(AgentScope(agent_id=agent, enforcement_mode="enforce"))
        try:
            owner_agent = await sr.addressable_principal(MagicMock(), "u1", ContextRole.OWNER)
        finally:
            set_agent_scope(None)
    assert owner_agent == _linked(agent=agent)


# #3091: a stored turn is un-forgotten only into a context that still
# passes the stored-turn private-target rule.
@pytest.mark.parametrize(
    ("events", "st", "action", "cause"),
    [
        (
            [ev(1, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by=ME, turn_row=True, turn_private=False),
            ACTION_SKIP,
            "turn_not_private",
        ),
        (
            [ev(1, "updated", 4, {"summary": "x"}), ev(2, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by=ME, turn_row=True, turn_private=False),
            ACTION_SKIP,
            "turn_not_private",
        ),
        (
            [ev(1, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by=ME, turn_row=True, turn_private=True),
            ACTION_UNFORGET,
            None,
        ),
        (
            # an ordinary row of a context that is no longer private: as before
            [ev(1, "forgotten", 4)],
            state(version=4, deleted=True, deleted_by=ME, turn_private=False),
            ACTION_UNFORGET,
            None,
        ),
        (
            # a live turn row: only values are put back, nothing becomes live
            [ev(1, "updated", 4, {"summary": "x"})],
            state(version=4, turn_row=True, turn_private=False),
            ACTION_RESTORE,
            None,
        ),
    ],
)
def test_plan_memory_turn_rows(events, st, action, cause):
    item = plan_memory(events, st)
    assert (item.action, item.cause) == (action, cause)
    assert cause is None or cause in sr.SKIP_CAUSES


def test_turn_pool_full_is_a_skip_cause():
    assert "turn_pool_full" in sr.SKIP_CAUSES


# ------------------------------------------------- the memory limit (#3223)


def _cap_refusal() -> Any:
    from config.plan_tiers import quota_gate_details
    from utils.exceptions import QuotaExceededError

    return QuotaExceededError(
        "Memory quota exceeded.",
        **quota_gate_details("free", "memories", current=3, limit=3),
        remedies=["cleanup"],
    )


def _curated() -> MagicMock:
    return MagicMock(source="manual")


@pytest.mark.asyncio
async def test_value_edits_run_before_unforgets():
    db = _db()
    unforget, edit = uuid.uuid4(), uuid.uuid4()
    executor = _executor(db, {unforget: _curated(), edit: _curated()})
    seen: list[uuid.UUID] = []

    async def restore(items: list[PlanItem]) -> None:
        seen.append(items[0].memory_id)

    executor._restore = restore  # type: ignore[method-assign]
    with (
        patch.object(sr, "_mark_handled", AsyncMock()),
        patch("db.point_writer_lock.hold_point_writer_lock", AsyncMock()),
    ):
        await executor.run(
            [
                PlanItem(unforget, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(1,)),
                PlanItem(edit, "updated", ACTION_RESTORE, values={"summary": "x"}, event_ids=(2,)),
            ]
        )
    assert seen == [edit, unforget]


@pytest.mark.asyncio
async def test_after_the_first_cap_refusal_later_unforgets_are_blocked_without_a_count():
    db = _db()
    first, second, turn = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    executor = _executor(
        db, {first: _curated(), second: _curated(), turn: MagicMock(source=sr.TURN_SOURCE)}
    )
    seen: list[uuid.UUID] = []
    refusal = _cap_refusal()

    async def restore(items: list[PlanItem]) -> None:
        seen.append(items[0].memory_id)
        if items[0].memory_id == first:
            raise refusal

    executor._restore = restore  # type: ignore[method-assign]
    marked: list[int] = []

    async def mark(_db: Any, ids: list[int], rollback_id: int) -> None:
        marked.extend(ids)

    with (
        patch.object(sr, "_mark_handled", mark),
        patch("db.point_writer_lock.hold_point_writer_lock", AsyncMock()),
    ):
        await executor.run(
            [
                PlanItem(first, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(1,)),
                PlanItem(second, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(2,)),
                PlanItem(turn, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(3,)),
            ]
        )
    # The stored turn is not on the memory count: it runs first, ahead of
    # every curated un-forget, so no refusal or time box holds it back.
    assert seen == [turn, first]
    assert [item.memory_id for item in executor.blocked] == [first, second]
    assert executor.cap_refusal is refusal
    assert executor.summary["failed"] == 0 and executor.failed_events == 0
    assert executor.summary["errors"] == []
    assert marked == [3]  # blocked events stay unhandled


@pytest.mark.asyncio
async def test_an_untyped_quota_error_is_a_failure_not_a_block():
    from utils.exceptions import QuotaExceededError

    db = _db()
    mid = uuid.uuid4()
    executor = _executor(db, {mid: _curated()})
    executor._restore = AsyncMock(side_effect=QuotaExceededError("Workspace x not found"))  # type: ignore[method-assign]
    with (
        patch.object(sr, "_mark_handled", AsyncMock()),
        patch("db.point_writer_lock.hold_point_writer_lock", AsyncMock()),
    ):
        await executor.run(
            [PlanItem(mid, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(1,))]
        )
    assert executor.blocked == [] and executor.cap_refusal is None
    assert executor.summary["failed"] == 1 and executor.failed_events == 1


@pytest.mark.asyncio
async def test_blocked_items_remain_and_never_complete_the_rollback():
    record = MagicMock(id=3, status="in_progress", summary={"restored": 1, "calls": 1})
    first, second = uuid.uuid4(), uuid.uuid4()
    items = [
        PlanItem(first, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(1,)),
        PlanItem(second, "forgotten", ACTION_UNFORGET, unforget=True, event_ids=(2, 3)),
    ]
    batch = sr._Batch(items=items, memories={}, events=3, remaining=0)
    executor = MagicMock(
        run=AsyncMock(),
        summary={**sr._empty_summary(), "restored": 1},
        failed_events=0,
        correlation_id=None,
        reembed_ids=[first],
        restored_ids=[first],
        forgotten_ids=[],
        forgotten_points=[],
        collection=None,
        deferred=[],
        blocked=[items[1]],
        cap_refusal=_cap_refusal(),
    )
    with patch.object(sr, "_Executor", MagicMock(return_value=executor)):
        result = await _run(_db(), record, batch)
    assert record.status == "in_progress"
    assert (result.events, result.remaining) == (1, 2)
    assert [item.memory_id for item in result.items] == [first]
    assert result.blocked == 1
    assert result.summary["blocked_items"] == [
        {"memory_id": str(second), "kind": "forgotten", "cause": "memory_limit"}
    ]
    assert result.memory_cap == {"current": 3, "limit": 3, "remedies": ["cleanup"]}
    # Retries do not inflate the record's totals.
    assert "blocked" not in record.summary and record.summary["calls"] == 2
