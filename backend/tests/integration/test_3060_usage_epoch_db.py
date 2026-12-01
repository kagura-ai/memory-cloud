"""The usage export epoch on Postgres (#3060).

A restored database keeps the stored ``txid`` values while the new cluster's
transaction counter starts lower. The counter cannot be lowered in a test,
so a restore is simulated the other way round: stored rows (and the purge
mark) are written with a ``txid`` above the current counter, and a reader's
cursor is shifted above the counter by the same offset. Writing ``epoch``
explicitly in an INSERT is done here only to simulate restored rows.

Every inserting connection commits before a raise runs: an open insert holds
the epoch lock shared, and the raise would wait for it.

The file leaves the database as it found it: it deletes only the rows it wrote
(its workspace's events and day counts, and gap rows written after the test
started) and puts back the retention row it found. Gap rows belong to every
workspace's stream, so the pages read here leave out the gap rows that were
there before the test.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from models.public_mcp_usage import (
    PublicMcpUsageDayCount,
    PublicMcpUsageEvent,
    PublicMcpUsageRetention,
)
from services import public_mcp_usage_epoch as epoch_service
from services.public_mcp_usage_epoch import (
    ensure_usage_epoch,
    raise_usage_epoch,
    read_epoch_state,
)
from services.public_mcp_usage_events import (
    UsageCursor,
    UsageEventInput,
    build_usage_event_row,
    decode_cursor,
    encode_cursor,
    read_usage_events_page,
)
from utils.exceptions import CursorAheadError, CursorExpiredError

pytestmark = pytest.mark.asyncio(loop_scope="session")

KEY = "k" * 40
WORKSPACE = UUID("7a000000-0000-4000-8000-000000003060")
# How far the simulated restored rows are above the counter.
AHEAD = 3_000
MAX_BIGINT = 2**63 - 1
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended('public_mcp_usage:epoch', 0))"


def _event_input() -> UsageEventInput:
    return UsageEventInput(
        endpoint_id=uuid4(),
        workspace_id=WORKSPACE,
        context_id=uuid4(),
        resource_pk=uuid4(),
        resource_id="catalog",
        tool="recall",
        outcome="success",
        era="session",
        started_at=datetime.now(UTC),
        duration_ms=5,
    )


def _row() -> dict:
    return build_usage_event_row(_event_input(), key=KEY, session_details_enabled=False).row


# Gap rows other files left behind: in every page, never this file's to delete.
_foreign_gaps: set[UUID] = set()


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    e, r = PublicMcpUsageEvent, PublicMcpUsageRetention

    async def delete_own_rows(s: AsyncSession, gaps_after: int) -> None:
        await s.execute(delete(e).where(e.workspace_id == WORKSPACE))
        await s.execute(delete(e).where(e.kind == "gap", e.id > gaps_after))
        await s.execute(
            delete(PublicMcpUsageDayCount).where(PublicMcpUsageDayCount.workspace_id == WORKSPACE)
        )

    async with factory() as s:
        found = (await s.execute(select(r).where(r.id == 1))).scalar_one_or_none()
        found_values: dict[str, Any] | None = (
            None if found is None else {c.key: getattr(found, c.key) for c in r.__table__.columns}
        )
        high_water = int((await s.execute(select(func.coalesce(func.max(e.id), 0)))).scalar_one())
        _foreign_gaps.clear()
        _foreign_gaps.update((await s.execute(select(e.event_id).where(e.kind == "gap"))).scalars())
        # This file's rows of an interrupted earlier run.
        await delete_own_rows(s, high_water)
        # The singleton, fresh for the test (epoch 0, mark 0); put back below.
        await s.execute(delete(r))
        await s.execute(insert(r).values(id=1))
        await s.commit()
    epoch_service.reset_epoch_check_state()
    try:
        yield factory
    finally:
        epoch_service.reset_epoch_check_state()
        async with factory() as s:
            await delete_own_rows(s, high_water)
            await s.execute(delete(r))
            if found_values is not None:
                await s.execute(insert(r).values(**found_values))
            await s.commit()
        _foreign_gaps.clear()


async def _insert(maker, **values) -> tuple[int, int, int]:
    async with maker() as s:
        row = (
            await s.execute(
                insert(PublicMcpUsageEvent)
                .values(**_row(), **values)
                .returning(
                    PublicMcpUsageEvent.epoch, PublicMcpUsageEvent.txid, PublicMcpUsageEvent.id
                )
            )
        ).one()
        await s.commit()
    return int(row.epoch), int(row.txid), int(row.id)


async def _snapshot(maker) -> tuple[int, int]:
    """(horizon, next transaction id) of a fresh snapshot."""
    async with maker() as s:
        row = (
            await s.execute(
                text(
                    "SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint, "
                    "pg_snapshot_xmax(pg_current_snapshot())::text::bigint"
                )
            )
        ).one()
    return int(row[0]), int(row[1])


async def _wait_sealed(maker, txid: int, timeout: float = 60.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while (await _snapshot(maker))[0] <= txid:
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"the horizon stayed at or below {txid}")
        await asyncio.sleep(0.05)


async def _page(maker, cursor: str | None = None, limit: int = 100):
    async with maker() as s:
        page = await read_usage_events_page(s, workspace_id=WORKSPACE, cursor=cursor, limit=limit)
    own = [item for item in page.events if item.event_id not in _foreign_gaps]
    return dataclasses.replace(page, events=own)


async def _stored_epoch(maker) -> int:
    async with maker() as s:
        return int(
            (
                await s.execute(
                    select(PublicMcpUsageRetention.epoch).where(PublicMcpUsageRetention.id == 1)
                )
            ).scalar_one()
        )


async def _restored_state(maker) -> tuple[int, int, int]:
    """One ordinary row and one 'restored' row above the counter; the purge
    mark just below the restored row. Returns the restored row's position."""
    await _insert(maker)
    _, next_txid = await _snapshot(maker)
    restored = await _insert(maker, txid=next_txid + AHEAD)
    async with maker() as s:
        await s.execute(
            update(PublicMcpUsageRetention)
            .where(PublicMcpUsageRetention.id == 1)
            .values(purged_through_txid=restored[1] - 1, purged_through_id=0)
        )
        await s.commit()
    return restored


# ---------------------------------------------------------------------------
# T1 / T3: the automatic raise
# ---------------------------------------------------------------------------


async def test_counter_behind_raises_and_the_cursor_continues(maker):
    restored = await _restored_state(maker)
    async with maker() as s:
        state = await read_epoch_state(s)
    assert state.epoch == 0
    assert state.counter_behind

    result = await ensure_usage_epoch(maker)
    assert result is not None and result.raised
    assert result.old_epoch == 0 and result.new_epoch > 0
    assert await _stored_epoch(maker) == result.new_epoch
    # Checked again: nothing more to do.
    assert await ensure_usage_epoch(maker) is None
    assert await _stored_epoch(maker) == result.new_epoch

    # A consumer holds a cursor at the restored row (it read it from the old
    # server). A new event sorts after it and is returned exactly once.
    held = encode_cursor(UsageCursor(0, restored[1], restored[2]))
    new_epoch, new_txid, _ = await _insert(maker)
    assert new_epoch == result.new_epoch
    await _wait_sealed(maker, new_txid)
    page = await _page(maker, cursor=held)
    assert len(page.events) == 1
    assert page.unsealed_events == 0
    again = await _page(maker, cursor=page.next_cursor)
    assert again.events == []
    # The restored rows are final now: a reader without a cursor gets all three.
    everything = await _page(maker)
    assert len(everything.events) == 3
    assert everything.unsealed_events == 0
    assert decode_cursor(everything.next_cursor).epoch == result.new_epoch


@pytest.mark.parametrize(
    "witness",
    ["mark_without_events", "mark_above_ordinary_events", "event_without_mark"],
)
async def test_each_stored_position_alone_raises_once(maker, witness):
    """The signal has two inputs, the current epoch's events and the purge
    mark; each one alone shows a restore. A restore after retention purged
    every event (or with only events below the new counter) leaves the mark
    as the only witness. A mark of an older epoch never counts: it stays
    above the counter after the raise and must not raise again."""
    if witness == "mark_above_ordinary_events":
        await _insert(maker)
    _, next_txid = await _snapshot(maker)
    witness_txid = next_txid + AHEAD
    if witness == "event_without_mark":
        await _insert(maker, txid=witness_txid)
    else:
        async with maker() as s:
            await s.execute(
                update(PublicMcpUsageRetention)
                .where(PublicMcpUsageRetention.id == 1)
                .values(purged_through_txid=witness_txid, purged_through_id=0)
            )
            await s.commit()
    async with maker() as s:
        state = await read_epoch_state(s)
    assert state.epoch == 0
    assert state.stored_max_txid == witness_txid
    assert state.counter_behind

    result = await ensure_usage_epoch(maker)
    assert result is not None and result.raised and result.old_epoch == 0
    # The epoch-0 positions are still above the counter; they no longer count.
    async with maker() as s:
        after = await read_epoch_state(s)
    assert after.epoch == result.new_epoch
    assert not after.counter_behind
    assert await ensure_usage_epoch(maker) is None
    assert await _stored_epoch(maker) == result.new_epoch

    # A reader restarting from the purge mark (or holding a cursor at the
    # restored event) receives a later event.
    if witness == "event_without_mark":
        restart = encode_cursor(UsageCursor(0, witness_txid, MAX_BIGINT))
    else:
        restart = encode_cursor(after.mark)
        assert after.mark == UsageCursor(0, witness_txid, 0)
    new_epoch, new_txid, _ = await _insert(maker)
    assert new_epoch == result.new_epoch
    await _wait_sealed(maker, new_txid)
    page = await _page(maker, cursor=restart)
    assert len(page.events) == 1
    assert (await _page(maker, cursor=page.next_cursor)).events == []


async def test_a_normal_check_changes_nothing(maker):
    await _insert(maker)
    async with maker() as s:
        xmin_before = (
            await s.execute(text("SELECT xmin::text FROM public_mcp_usage_retention WHERE id = 1"))
        ).scalar_one()
    assert await ensure_usage_epoch(maker) is None
    async with maker() as s:
        xmin_after = (
            await s.execute(text("SELECT xmin::text FROM public_mcp_usage_retention WHERE id = 1"))
        ).scalar_one()
        state = await read_epoch_state(s)
    assert xmin_after == xmin_before
    assert state.epoch == 0 and not state.counter_behind


# ---------------------------------------------------------------------------
# T2: a cursor ahead of the server
# ---------------------------------------------------------------------------


async def test_a_cursor_ahead_of_the_server_is_refused(maker):
    # An idle reader's cursor: an empty page after the counter moved on.
    idle = await _page(maker)
    cursor = decode_cursor(idle.next_cursor)
    assert cursor.epoch == 0 and cursor.id == MAX_BIGINT
    # The same picture as a restore that lowered the counter by AHEAD: the
    # cursor is above the counter, and no stored row shows it.
    held = encode_cursor(UsageCursor(0, cursor.txid + AHEAD, cursor.id))
    _, txid, _ = await _insert(maker)
    await _wait_sealed(maker, txid)
    async with maker() as s:
        assert not (await read_epoch_state(s)).counter_behind
    assert await ensure_usage_epoch(maker) is None  # no raise: no stored value shows it

    with pytest.raises(CursorAheadError) as refused:
        await _page(maker, cursor=held)
    assert refused.value.status_code == 410
    assert refused.value.error_code == "cursor_expired"
    oldest = refused.value.details["oldest_cursor"]
    assert decode_cursor(oldest) == UsageCursor(0, 0, 0)
    restart = await _page(maker, cursor=oldest)
    assert len(restart.events) == 1

    # A cursor of an epoch above the server's is ahead too.
    with pytest.raises(CursorAheadError):
        await _page(maker, cursor=encode_cursor(UsageCursor(1, 0, 0)))

    # After a raise, a cursor of the older epoch may hold any txid.
    result = await raise_usage_epoch(maker, reason="operator")
    assert result.raised
    old_epoch_far = await _page(maker, cursor=held)
    assert old_epoch_far.events == []
    _, txid, _ = await _insert(maker)
    await _wait_sealed(maker, txid)
    assert len((await _page(maker, cursor=held)).events) == 1
    with pytest.raises(CursorAheadError):
        await _page(maker, cursor=encode_cursor(UsageCursor(result.new_epoch + 1, 0, 0)))


# ---------------------------------------------------------------------------
# T4 / T5 / T16: concurrency and bounds of the raise
# ---------------------------------------------------------------------------


async def test_concurrent_checks_of_one_process_share_one_raise(maker):
    await _restored_state(maker)
    results = await asyncio.gather(*(ensure_usage_epoch(maker) for _ in range(3)))
    assert len({id(r) for r in results}) == 1
    assert results[0] is not None and results[0].raised
    assert await _stored_epoch(maker) == results[0].new_epoch


async def test_concurrent_raises_of_separate_processes_raise_once(maker):
    # Each process runs its own raise; the epoch lock serialises them, and
    # the later ones re-read the signal under it.
    await _restored_state(maker)
    results = await asyncio.gather(
        *(raise_usage_epoch(maker, reason="counter_behind") for _ in range(3))
    )
    raised = [r for r in results if r.raised]
    assert len(raised) == 1
    assert await _stored_epoch(maker) == raised[0].new_epoch


async def test_a_raise_waits_for_an_open_batch(maker):
    async with maker() as batch:
        open_row = (
            await batch.execute(
                insert(PublicMcpUsageEvent)
                .values(**_row())
                .returning(PublicMcpUsageEvent.epoch, PublicMcpUsageEvent.id)
            )
        ).one()
        assert open_row.epoch == 0
        with pytest.raises(DBAPIError) as timed_out:
            await raise_usage_epoch(maker, reason="operator", lock_timeout="200ms")
        assert "lock timeout" in str(timed_out.value).lower()
        await batch.commit()
    result = await raise_usage_epoch(maker, reason="operator", lock_timeout="200ms")
    assert result.raised
    async with maker() as s:
        stored = (
            await s.execute(
                select(PublicMcpUsageEvent.epoch).where(PublicMcpUsageEvent.id == open_row.id)
            )
        ).scalar_one()
    assert stored == 0


async def test_an_insert_behind_a_raise_gets_the_new_epoch(maker):
    async with maker() as raiser:
        await raiser.execute(text(LOCK_SQL))
        await raiser.execute(
            update(PublicMcpUsageRetention).where(PublicMcpUsageRetention.id == 1).values(epoch=42)
        )
        pending = asyncio.create_task(_insert(maker))
        await asyncio.sleep(0.3)
        assert not pending.done()
        await raiser.commit()
    epoch, _, _ = await asyncio.wait_for(pending, 10)
    assert epoch == 42


async def test_a_raise_gives_up_within_its_lock_timeout(maker):
    async with maker() as holder:
        await holder.execute(text(LOCK_SQL))
        started = time.monotonic()
        with pytest.raises(DBAPIError):
            await raise_usage_epoch(maker, reason="operator")
        elapsed = time.monotonic() - started
        await holder.rollback()
    assert 2.5 <= elapsed < epoch_service.EPOCH_CHECK_TIMEOUT_SECONDS
    assert await _stored_epoch(maker) == 0


# ---------------------------------------------------------------------------
# T6: pages across a raise
# ---------------------------------------------------------------------------


async def test_a_page_across_a_raise_skips_nothing(maker):
    _, txid, _ = await _insert(maker)
    await _wait_sealed(maker, txid)
    first = await _page(maker)
    assert len(first.events) == 1
    before = decode_cursor(first.next_cursor)
    assert before.epoch == 0

    result = await raise_usage_epoch(maker, reason="operator")
    new_epoch, txid, _ = await _insert(maker)
    assert new_epoch == result.new_epoch
    await _wait_sealed(maker, txid)

    page = await _page(maker, cursor=first.next_cursor)
    assert len(page.events) == 1
    assert not page.has_more
    # A non-empty last page: the sealed horizon of the page's own epoch.
    assert decode_cursor(page.next_cursor) == UsageCursor(
        result.new_epoch, page.horizon - 1, MAX_BIGINT
    )
    assert (await _page(maker, cursor=page.next_cursor)).events == []


# ---------------------------------------------------------------------------
# T15: no retention row (create_all databases)
# ---------------------------------------------------------------------------


async def test_without_a_retention_row(maker):
    async with maker() as s:
        await s.execute(delete(PublicMcpUsageRetention))
        await s.commit()
    epoch, txid, _ = await _insert(maker)
    assert epoch == 0
    await _wait_sealed(maker, txid)
    page = await _page(maker)
    assert len(page.events) == 1
    assert decode_cursor(page.next_cursor).epoch == 0
    assert await ensure_usage_epoch(maker) is None
    result = await raise_usage_epoch(maker, reason="operator")
    assert result.raised and result.old_epoch == 0
    assert await _stored_epoch(maker) == result.new_epoch


# ---------------------------------------------------------------------------
# T7 (reader half): an expired cursor's oldest_cursor in a later epoch
# ---------------------------------------------------------------------------


async def test_a_cursor_below_a_later_epoch_mark_is_expired(maker):
    result = await raise_usage_epoch(maker, reason="operator")
    async with maker() as s:
        await s.execute(
            update(PublicMcpUsageRetention)
            .where(PublicMcpUsageRetention.id == 1)
            .values(
                purged_through_epoch=result.new_epoch, purged_through_txid=5, purged_through_id=6
            )
        )
        await s.commit()
    with pytest.raises(CursorExpiredError) as expired:
        await _page(maker, cursor=encode_cursor(UsageCursor(0, 10, 10)))
    assert not isinstance(expired.value, CursorAheadError)
    oldest = expired.value.details["oldest_cursor"]
    assert decode_cursor(oldest) == UsageCursor(result.new_epoch, 5, 6)


# ---------------------------------------------------------------------------
# T12 (DB half): the writer confirms the epoch before its batch
# ---------------------------------------------------------------------------


async def test_the_writer_raises_before_writing_after_a_restore(maker):
    from services.public_mcp_usage_writer import PublicMcpUsageWriter

    restored = await _restored_state(maker)
    writer = PublicMcpUsageWriter(
        session_factory=maker,
        queue_size=10,
        flush_interval=0.05,
        write_timeout=5.0,
        key=KEY,
        session_details_enabled=False,
    )
    writer.offer(_event_input())
    writer.start()
    await writer.stop(timeout=5)
    stored = await _stored_epoch(maker)
    assert stored > 0
    async with maker() as s:
        written = (
            await s.execute(
                select(PublicMcpUsageEvent.epoch, PublicMcpUsageEvent.txid).where(
                    PublicMcpUsageEvent.workspace_id == WORKSPACE,
                    PublicMcpUsageEvent.id > restored[2],
                )
            )
        ).all()
    assert [w.epoch for w in written] == [stored]
    _, txid = written[0]
    await _wait_sealed(maker, txid)
    page = await _page(maker, cursor=encode_cursor(UsageCursor(0, restored[1], restored[2])))
    assert len(page.events) == 1


# ---------------------------------------------------------------------------
# A raise that outlasts its caller's time budget
# ---------------------------------------------------------------------------

_ADVISORY_LOCKS = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"


async def _open_batch_holding_the_lock(maker, held: float) -> None:
    """An insert transaction (it holds the epoch lock shared) open for ``held`` s."""
    async with maker() as batch:
        await batch.execute(insert(PublicMcpUsageEvent).values(**_row()))
        await asyncio.sleep(held)
        await batch.commit()


async def test_a_writer_with_a_short_write_timeout_raises_behind_an_open_batch(maker):
    """The raise waits for the epoch lock longer than the writer's write
    timeout: it still completes and the batch is written, not dropped."""
    from services.public_mcp_usage_writer import PublicMcpUsageWriter

    restored = await _restored_state(maker)
    writer = PublicMcpUsageWriter(
        session_factory=maker,
        queue_size=10,
        flush_interval=0.05,
        write_timeout=0.5,
        retry_backoff=0.1,
        key=KEY,
        session_details_enabled=False,
    )
    holder = asyncio.create_task(_open_batch_holding_the_lock(maker, held=1.5))
    await asyncio.sleep(0.2)
    writer.start()
    writer.offer(_event_input())
    await holder
    await writer.stop(timeout=5)
    assert writer.health().dropped_since_start == 0
    stored = await _stored_epoch(maker)
    assert stored > 0
    async with maker() as s:
        epochs = (
            await s.execute(
                select(PublicMcpUsageEvent.epoch).where(
                    PublicMcpUsageEvent.workspace_id == WORKSPACE,
                    PublicMcpUsageEvent.id > restored[2],
                )
            )
        ).scalars()
        # The holder's row (epoch 0, it was open before the raise) and the batch.
        assert sorted(epochs) == [0, stored]
        gaps = (
            await s.execute(
                select(func.count()).where(
                    PublicMcpUsageEvent.kind == "gap", PublicMcpUsageEvent.id > restored[2]
                )
            )
        ).scalar_one()
    assert gaps == 0


async def test_a_raise_its_caller_gave_up_on_completes_and_releases_the_lock(maker):
    await _restored_state(maker)
    holder = asyncio.create_task(_open_batch_holding_the_lock(maker, held=1.0))
    await asyncio.sleep(0.2)
    with pytest.raises(TimeoutError):
        await epoch_service.ensure_usage_epoch_recent(maker, timeout=0.2)
    await holder
    deadline = time.monotonic() + 5
    while await _stored_epoch(maker) == 0:
        assert time.monotonic() < deadline, "the raise did not complete on its own"
        await asyncio.sleep(0.05)
    async with maker() as s:
        assert (await s.execute(text(_ADVISORY_LOCKS))).scalar_one() == 0
    # The next check finds the order confirmed: nothing more to raise.
    assert await ensure_usage_epoch(maker) is None
