"""The usage export order after a logical restore, on Postgres (#3059).

A restored database keeps the stored ``txid`` values while the new cluster's
transaction counter starts lower. The counter cannot be lowered in a test,
so the restored state is simulated the other way round: a stored row (and
the purge mark) is written with a ``txid`` above the current counter. The
detection then reports it, the catch-up consumes transaction ids until the
counter is above, and an event inserted afterwards sorts after the stored
rows and is returned by the export page to a cursor held at the restored row.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from models.public_mcp_usage import PublicMcpUsageEvent, PublicMcpUsageRetention
from services.public_mcp_usage_events import (
    UsageCursor,
    UsageEventInput,
    build_usage_event_row,
    encode_cursor,
    read_usage_events_page,
)
from services.public_mcp_usage_txid import (
    CatchUpRefusedError,
    catch_up_usage_txid_order,
    read_txid_order,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

KEY = "k" * 40
WORKSPACE = UUID("7a000000-0000-4000-8000-000000003059")
# How far the simulated restored rows are above the counter.
AHEAD = 3_000


def _row() -> dict:
    return build_usage_event_row(
        UsageEventInput(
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
        ),
        key=KEY,
        session_details_enabled=False,
    ).row


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        await s.execute(delete(PublicMcpUsageEvent))
        await s.execute(delete(PublicMcpUsageRetention))
        await s.execute(insert(PublicMcpUsageRetention).values(id=1))
        await s.commit()
    yield factory
    async with factory() as s:
        await s.execute(delete(PublicMcpUsageEvent))
        await s.execute(delete(PublicMcpUsageRetention))
        await s.commit()


async def _insert(maker, **values) -> tuple[int, int]:
    async with maker() as s:
        row = (
            await s.execute(
                insert(PublicMcpUsageEvent)
                .values(**_row(), **values)
                .returning(PublicMcpUsageEvent.txid, PublicMcpUsageEvent.id)
            )
        ).one()
        await s.commit()
    return int(row.txid), int(row.id)


async def _wait_sealed(maker, txid: int, timeout: float = 60.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        async with maker() as s:
            horizon = int(
                (
                    await s.execute(
                        text("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint")
                    )
                ).scalar_one()
            )
        if horizon > txid:
            return
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"the horizon stayed at or below {txid}")
        await asyncio.sleep(0.05)


async def _restored_state(maker) -> tuple[int, int]:
    """One ordinary row, and one 'restored' row above the counter; the purge
    mark just below the restored row. Returns the restored row's position."""
    await _insert(maker)
    async with maker() as s:
        order = await read_txid_order(s)
    restored = await _insert(maker, txid=order.next_txid + AHEAD)
    async with maker() as s:
        await s.execute(
            update(PublicMcpUsageRetention)
            .where(PublicMcpUsageRetention.id == 1)
            .values(purged_through_txid=restored[0] - 1, purged_through_id=0)
        )
        await s.commit()
    return restored


async def test_detection_and_catch_up_restore_the_export_order(maker, async_engine):
    restored_txid, restored_id = await _restored_state(maker)

    async with maker() as s:
        order = await read_txid_order(s)
    assert order.stored_max == restored_txid
    assert order.behind
    assert AHEAD - 20 <= order.ids_to_consume <= AHEAD + 1

    # Before the catch-up: the restored row is above the horizon (unsealed),
    # and a new event sorts below it, so a cursor at the restored row never
    # gets it.
    early_txid, _ = await _insert(maker)
    assert early_txid < restored_txid

    async with async_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        dry = await catch_up_usage_txid_order(conn, dry_run=True)
        assert dry.consumed == 0 and dry.before.behind
        steps = []
        result = await catch_up_usage_txid_order(conn, batch_size=1_000, progress=steps.append)
        # Idempotent: a second run finds nothing to do.
        again = await catch_up_usage_txid_order(conn, batch_size=1_000)

    assert result.done
    assert result.consumed >= order.ids_to_consume - 10
    assert len(steps) >= 3 and steps[-1].remaining == 0
    assert again.consumed == 0 and not again.before.behind
    async with maker() as s:
        assert not (await read_txid_order(s)).behind

    # After: a new event sorts after the restored row, and the export page
    # returns it to a cursor held at the restored row.
    new_txid, new_id = await _insert(maker)
    assert new_txid > restored_txid
    await _wait_sealed(maker, new_txid)
    async with maker() as s:
        page = await read_usage_events_page(
            s, workspace_id=WORKSPACE, cursor=encode_cursor(UsageCursor(restored_txid, restored_id))
        )
    assert len(page.events) == 1
    assert page.unsealed_events == 0
    async with maker() as s:
        new_event_id = (
            await s.execute(
                text("SELECT event_id FROM public_mcp_usage_events WHERE id = :i"), {"i": new_id}
            )
        ).scalar_one()
    assert page.events[0].event_id == new_event_id


async def test_a_need_above_the_bound_is_refused_before_anything_is_consumed(maker, async_engine):
    await _restored_state(maker)
    async with maker() as s:
        before = await read_txid_order(s)

    async with async_engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        with pytest.raises(CatchUpRefusedError):
            await catch_up_usage_txid_order(conn, max_ids=AHEAD // 2)

    async with maker() as s:
        after = await read_txid_order(s)
    assert after.behind
    # Nothing consumed by the refused run (other sessions may have moved it a little).
    assert after.next_txid - before.next_txid < 50
