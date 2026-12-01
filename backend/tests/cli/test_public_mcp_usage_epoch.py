"""The usage export epoch command (#3060): arguments, report, exit codes; no database."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli import public_mcp_usage_epoch as cli
from services.public_mcp_usage_epoch import EpochState, RaiseResult
from services.public_mcp_usage_events import UsageCursor

STATE = EpochState(
    epoch=0,
    raised_at=None,
    stored_max_txid=10,
    next_txid=500,
    mark=UsageCursor(0, 7, 3),
)


def test_raise_is_the_only_subcommand():
    assert cli.parse(["raise"]).dry_run is False
    assert cli.parse(["raise", "--dry-run"]).dry_run is True
    with pytest.raises(SystemExit) as usage:
        cli.parse([])
    assert usage.value.code == 2
    with pytest.raises(SystemExit) as usage:
        cli.parse(["status"])
    assert usage.value.code == 2


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _run(argv, *, state=STATE, raised=None, error=None):
    engine = MagicMock()
    engine.dispose = AsyncMock()
    read = AsyncMock(return_value=state)
    do_raise = AsyncMock(side_effect=error) if error else AsyncMock(return_value=raised)
    with (
        patch("cli._env_guard.require_settings"),
        patch("db.base._get_engine", return_value=engine),
        patch("db.base._get_session_factory", return_value=_Session),
        patch.object(cli, "read_epoch_state", read),
        patch.object(cli, "raise_usage_epoch", do_raise),
    ):
        code = await cli.run(cli.parse(argv))
    engine.dispose.assert_awaited_once()
    return code, read, do_raise


@pytest.mark.asyncio
async def test_dry_run_changes_nothing_and_reports(capsys):
    state = EpochState(
        epoch=1_800_000_000_000_000,
        raised_at=datetime(2026, 12, 1, 3, 0),
        stored_max_txid=900,
        next_txid=500,
        mark=UsageCursor(1_800_000_000_000_000, 7, 3),
    )
    code, read, do_raise = await _run(["raise", "--dry-run"], state=state)
    assert code == 0
    read.assert_awaited_once()
    do_raise.assert_not_awaited()
    out = capsys.readouterr().out
    assert "epoch: 1800000000000000" in out
    assert "raised at: 2026-12-01T03:00:00Z" in out
    assert "counter behind: yes" in out
    assert "purge mark: (1800000000000000, 7, 3)" in out
    assert "dry run" in out


@pytest.mark.asyncio
async def test_raise_raises_without_the_signal(capsys):
    code, _, do_raise = await _run(["raise"], raised=RaiseResult(True, 0, 42, "operator"))
    assert code == 0
    assert do_raise.await_args.kwargs["reason"] == "operator"
    assert "raised the usage export epoch from 0 to 42" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_a_failure_exits_1(capsys):
    code, _, _ = await _run(["raise"], error=TimeoutError("lock"))
    assert code == 1
    assert "error:" in capsys.readouterr().err
