"""The post-restore catch-up command's arguments and report (#3059); no database."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli import public_mcp_usage_txid_catch_up as cli
from services.public_mcp_usage_txid import CatchUpRefusedError, CatchUpResult, TxidOrder


def test_defaults():
    args = cli.parse([])
    assert (args.dry_run, args.batch_size, args.max_ids) == (False, 10_000, 50_000_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [["--batch-size", "0"], ["--max-ids", "0"]])
async def test_bad_bounds_are_a_usage_error(argv, capsys):
    assert await cli.run(cli.parse(argv)) == 2
    assert "error:" in capsys.readouterr().err


def _engine():
    conn = MagicMock()
    conn.execution_options = AsyncMock(return_value=conn)

    @asynccontextmanager
    async def connect():
        yield conn

    engine = MagicMock()
    engine.connect = connect
    engine.dispose = AsyncMock()
    return engine


async def _run(argv, outcome):
    catch_up = (
        AsyncMock(side_effect=outcome)
        if isinstance(outcome, Exception)
        else AsyncMock(return_value=outcome)
    )
    with (
        patch("cli._env_guard.require_settings"),
        patch("db.base._get_engine", return_value=_engine()),
        patch.object(cli, "catch_up_usage_txid_order", catch_up),
    ):
        return await cli.run(cli.parse(argv)), catch_up


@pytest.mark.asyncio
async def test_nothing_to_do(capsys):
    order = TxidOrder(1, 10)
    code, _ = await _run([], CatchUpResult(order, order, 0, False))
    assert code == 0
    assert capsys.readouterr().out.startswith("nothing to do")


@pytest.mark.asyncio
async def test_dry_run_prints_the_need(capsys):
    order = TxidOrder(1_009, 10)
    code, catch_up = await _run(["--dry-run"], CatchUpResult(order, order, 0, True))
    assert code == 0
    assert catch_up.await_args.kwargs["dry_run"] is True
    assert "would consume 1000 transaction ids" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_refused_exits_1(capsys):
    code, _ = await _run(["--max-ids", "5"], CatchUpRefusedError("too many"))
    assert code == 1
    assert capsys.readouterr().out.startswith("refused:")


@pytest.mark.asyncio
async def test_stopped_at_the_bound_exits_1(capsys):
    code, _ = await _run([], CatchUpResult(TxidOrder(500, 10), TxidOrder(500, 300), 290, False))
    assert code == 1
    assert "stopped at the bound" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_done_exits_0(capsys):
    code, catch_up = await _run(
        ["--batch-size", "7", "--max-ids", "900"],
        CatchUpResult(TxidOrder(500, 10), TxidOrder(500, 501), 491, False),
    )
    assert code == 0
    assert catch_up.await_args.kwargs["batch_size"] == 7
    assert catch_up.await_args.kwargs["max_ids"] == 900
    assert "done: consumed 491" in capsys.readouterr().out


def test_at_least_defaults_to_the_stored_values_only():
    assert cli.parse([]).at_least == 0
    assert cli.parse(["--at-least", "9000000"]).at_least == 9_000_000


@pytest.mark.asyncio
async def test_a_negative_target_is_a_usage_error(capsys):
    assert await cli.run(cli.parse(["--at-least", "-1"])) == 2
    assert "error:" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_at_least_is_passed_and_silences_the_note(capsys):
    before = TxidOrder(500, 10, at_least=9_000)
    code, catch_up = await _run(
        ["--at-least", "9000", "--max-ids", "10000"],
        CatchUpResult(before, TxidOrder(500, 9_000, at_least=9_000), 8_990, False),
    )
    assert code == 0
    assert catch_up.await_args.kwargs["at_least"] == 9_000
    out = capsys.readouterr().out
    assert "done: consumed 8990" in out
    assert cli.LOWER_BOUND_NOTE not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_without_at_least_the_result_says_it_is_a_lower_bound(dry_run, capsys):
    argv = ["--dry-run"] if dry_run else []
    after = TxidOrder(500, 10) if dry_run else TxidOrder(500, 501)
    code, _ = await _run(
        argv, CatchUpResult(TxidOrder(500, 10), after, 0 if dry_run else 491, dry_run)
    )
    assert code == 0
    assert cli.LOWER_BOUND_NOTE in capsys.readouterr().out
