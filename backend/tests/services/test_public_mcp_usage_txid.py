"""The usage export order check and catch-up arithmetic (#3059); no database."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import public_mcp_usage_txid as txid
from services.public_mcp_usage_txid import (
    CatchUpRefusedError,
    TxidOrder,
    catch_up_usage_txid_order,
    consume_transaction_ids,
    difference_class,
    next_batch,
)


@pytest.mark.parametrize(
    ("stored", "next_txid", "need"),
    [(0, 1, 0), (99, 100, 0), (100, 100, 1), (150, 100, 51), (10, 1_000, 0)],
)
def test_ids_to_consume_puts_the_next_transaction_after_every_stored_row(stored, next_txid, need):
    order = TxidOrder(stored_max=stored, next_txid=next_txid)
    assert order.ids_to_consume == need
    assert order.behind is (need > 0)


@pytest.mark.parametrize(
    ("ids", "cls"),
    [(0, "0"), (-5, "0"), (1, "1e0"), (9, "1e0"), (10, "1e1"), (999_999, "1e5"), (10**6, "1e6")],
)
def test_difference_class_is_the_power_of_ten(ids, cls):
    assert difference_class(ids) == cls


def test_difference_class_caps_huge_values():
    assert difference_class(10**18) == "1e15+"


@pytest.mark.parametrize(
    ("remaining", "consumed", "batch", "bound", "expected"),
    [
        (0, 0, 10, 100, 0),
        (5, 0, 10, 100, 5),
        (50, 0, 10, 100, 10),
        (50, 95, 10, 100, 5),
        (50, 100, 10, 100, 0),
    ],
)
def test_next_batch_never_passes_the_need_or_the_bound(remaining, consumed, batch, bound, expected):
    assert (
        next_batch(remaining=remaining, consumed=consumed, batch_size=batch, max_ids=bound)
        == expected
    )


def test_behind_logs_one_warning_with_the_class_only():
    with patch.object(txid, "logger") as logger:
        txid.log_txid_order(TxidOrder(stored_max=123_456_789, next_txid=1_000))
        txid.log_txid_order(TxidOrder(stored_max=10, next_txid=1_000))
    logger.warning.assert_called_once()
    args, kwargs = logger.warning.call_args
    assert args == ("public_mcp_usage_txid_order_behind",)
    assert kwargs == {"ids_behind_class": "1e8", "repair": txid.CATCH_UP_COMMAND}


@pytest.mark.asyncio
async def test_a_failed_startup_check_is_logged_and_ignored():
    async def broken_db():
        raise ConnectionRefusedError("no database")
        yield  # pragma: no cover

    with patch("db.base.get_db", broken_db), patch.object(txid, "logger") as logger:
        assert await txid.check_usage_txid_order_at_startup(timeout=1) is None
    logger.warning.assert_called_once_with(
        "public_mcp_usage_txid_check_failed", error_type="ConnectionRefusedError"
    )


@pytest.mark.asyncio
async def test_the_startup_check_reads_once_and_logs():
    order = TxidOrder(stored_max=5_000, next_txid=10)

    async def db_gen():
        yield MagicMock()

    with (
        patch("db.base.get_db", db_gen),
        patch.object(txid, "read_txid_order", AsyncMock(return_value=order)) as read,
        patch.object(txid, "logger") as logger,
    ):
        assert await txid.check_usage_txid_order_at_startup() == order
    read.assert_awaited_once()
    logger.warning.assert_called_once()


def _conn() -> MagicMock:
    conn = MagicMock()
    conn.execute = AsyncMock()
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, -1, txid.CATCH_UP_MAX_BATCH + 1, 1.5, "10", True])
async def test_consume_refuses_a_count_out_of_range(count):
    with pytest.raises(ValueError):
        await consume_transaction_ids(_conn(), count)


@pytest.mark.asyncio
async def test_consume_runs_one_server_side_loop():
    conn = _conn()
    await consume_transaction_ids(conn, 250)
    sql = str(conn.execute.await_args.args[0])
    assert sql.startswith("DO $$")
    assert "1..250 LOOP" in sql and "pg_current_xact_id()" in sql and "COMMIT" in sql


def _reads(*orders: TxidOrder) -> AsyncMock:
    return AsyncMock(side_effect=list(orders))


@pytest.mark.asyncio
async def test_catch_up_is_idempotent_when_the_counter_is_above():
    conn = _conn()
    with patch.object(txid, "read_txid_order", _reads(TxidOrder(10, 100))):
        result = await catch_up_usage_txid_order(conn)
    assert result.consumed == 0 and result.done
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_dry_run_consumes_nothing():
    conn = _conn()
    with patch.object(txid, "read_txid_order", _reads(TxidOrder(1_000, 100))):
        result = await catch_up_usage_txid_order(conn, dry_run=True)
    assert result.dry_run and result.consumed == 0 and result.before.ids_to_consume == 901
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_need_above_the_bound_is_refused_before_anything_runs():
    conn = _conn()
    with (
        patch.object(txid, "read_txid_order", _reads(TxidOrder(1_000, 100))),
        pytest.raises(CatchUpRefusedError),
    ):
        await catch_up_usage_txid_order(conn, max_ids=900)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_catch_up_batches_and_rereads_the_need():
    conn = _conn()
    consume = AsyncMock()
    steps = []
    # 250 to go; another session consumes 30 ids during the first batch.
    reads = _reads(
        TxidOrder(349, 100), TxidOrder(349, 230), TxidOrder(349, 330), TxidOrder(349, 350)
    )
    with (
        patch.object(txid, "read_txid_order", reads),
        patch.object(txid, "consume_transaction_ids", consume),
    ):
        result = await catch_up_usage_txid_order(conn, batch_size=100, progress=steps.append)
    assert [c.args[1] for c in consume.await_args_list] == [100, 100, 20]
    assert [(s.consumed, s.remaining) for s in steps] == [(100, 120), (200, 20), (220, 0)]
    assert result.done and result.consumed == 220


@pytest.mark.asyncio
async def test_catch_up_stops_at_the_bound():
    conn = _conn()
    consume = AsyncMock()
    # The need grows past the bound (a writer still running): the run stops.
    reads = _reads(TxidOrder(199, 100), TxidOrder(10_000, 150), TxidOrder(10_000, 200))
    with (
        patch.object(txid, "read_txid_order", reads),
        patch.object(txid, "consume_transaction_ids", consume),
    ):
        result = await catch_up_usage_txid_order(conn, batch_size=50, max_ids=100)
    assert result.consumed == 100 and not result.done


@pytest.mark.parametrize(("batch", "bound"), [(0, 10), (txid.CATCH_UP_MAX_BATCH + 1, 10), (10, 0)])
def test_bounds_are_validated(batch, bound):
    with pytest.raises(ValueError):
        txid.validate_catch_up_bounds(batch_size=batch, max_ids=bound)


def test_order_reads_both_stored_positions():
    row = SimpleNamespace(events_max=None, mark=7, next_txid=3)
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(one=MagicMock(return_value=row)))
    import asyncio

    order = asyncio.run(txid.read_txid_order(db))
    assert order == TxidOrder(stored_max=7, next_txid=3)


@pytest.mark.parametrize(
    ("stored", "next_txid", "at_least", "need"),
    [
        # The old server's counter is above every stored row (an idle reader's
        # cursor sits there): the target is the given value.
        (5_000, 1_000, 9_000, 8_000),
        (5_000, 9_000, 9_000, 0),
        # A value below the stored rows never lowers the target.
        (5_000, 1_000, 10, 4_001),
        (5_000, 1_000, 0, 4_001),
    ],
)
def test_at_least_raises_the_target_above_the_stored_rows(stored, next_txid, at_least, need):
    order = TxidOrder(stored_max=stored, next_txid=next_txid, at_least=at_least)
    assert order.ids_to_consume == need
    assert order.target == max(stored + 1, at_least)


@pytest.mark.parametrize("at_least", [-1, txid.TXID_MAX + 1])
def test_at_least_is_validated(at_least):
    with pytest.raises(ValueError):
        txid.validate_catch_up_bounds(batch_size=10, max_ids=10, at_least=at_least)


@pytest.mark.asyncio
async def test_catch_up_reads_every_need_with_the_target():
    conn = _conn()
    consume = AsyncMock()
    reads = _reads(TxidOrder(10, 100, at_least=300), TxidOrder(10, 300, at_least=300))
    with (
        patch.object(txid, "read_txid_order", reads),
        patch.object(txid, "consume_transaction_ids", consume),
    ):
        result = await catch_up_usage_txid_order(conn, batch_size=500, at_least=300)
    assert [c.kwargs for c in reads.await_args_list] == [{"at_least": 300}] * 2
    assert [c.args[1] for c in consume.await_args_list] == [200]
    assert result.done


@pytest.mark.asyncio
async def test_a_dry_run_reports_the_need_to_the_target():
    conn = _conn()
    with patch.object(txid, "read_txid_order", _reads(TxidOrder(10, 100, at_least=1_000))):
        result = await catch_up_usage_txid_order(conn, dry_run=True, at_least=1_000)
    assert result.before.ids_to_consume == 900
    conn.execute.assert_not_awaited()


def test_order_carries_the_target():
    row = SimpleNamespace(events_max=4, mark=None, next_txid=3)
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(one=MagicMock(return_value=row)))
    import asyncio

    order = asyncio.run(txid.read_txid_order(db, at_least=50))
    assert order == TxidOrder(stored_max=4, next_txid=3, at_least=50)
    assert order.ids_to_consume == 47
