"""#3091: the daily retention job for stored turns — switch, single-flight,
failure and scheduling."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.turn_retention import TurnRetentionResult
from tasks import turn_retention_tasks
from tasks.job_runs import job_failed
from tests.tasks.conftest import mock_get_db_factory


def _single_flight(acquired: bool):
    @asynccontextmanager
    async def _cm(_key):
        yield acquired

    return _cm


def _settings(enabled: bool = True):
    return patch.object(
        turn_retention_tasks,
        "get_settings",
        return_value=SimpleNamespace(turn_retention_sweep_enabled=enabled),
    )


@pytest.mark.asyncio
async def test_the_switch_off_skips() -> None:
    with (
        _settings(False),
        patch.object(turn_retention_tasks, "run_turn_retention", new=AsyncMock()) as run,
    ):
        assert await turn_retention_tasks.turn_retention_sweep() == {"skipped": 1}
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_held_lock_skips() -> None:
    with (
        _settings(),
        patch.object(turn_retention_tasks, "single_flight", _single_flight(False)),
        patch.object(turn_retention_tasks, "run_turn_retention", new=AsyncMock()) as run,
    ):
        assert await turn_retention_tasks.turn_retention_sweep() == {"skipped": 1}
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_run_returns_its_counts() -> None:
    result = TurnRetentionResult(contexts=2, expired=7, expired_unjudged=3, truncated=0)
    with (
        _settings(),
        patch.object(turn_retention_tasks, "single_flight", _single_flight(True)),
        patch.object(turn_retention_tasks, "get_db", mock_get_db_factory(MagicMock())),
        patch.object(
            turn_retention_tasks, "run_turn_retention", new=AsyncMock(return_value=result)
        ),
    ):
        counts = await turn_retention_tasks.turn_retention_sweep()
    assert counts == {"contexts": 2, "expired": 7, "expired_unjudged": 3, "truncated": 0}


@pytest.mark.asyncio
async def test_an_exception_returns_job_failed() -> None:
    with (
        _settings(),
        patch.object(turn_retention_tasks, "single_flight", _single_flight(True)),
        patch.object(turn_retention_tasks, "get_db", mock_get_db_factory(MagicMock())),
        patch.object(
            turn_retention_tasks, "run_turn_retention", new=AsyncMock(side_effect=OSError())
        ),
    ):
        assert await turn_retention_tasks.turn_retention_sweep() == job_failed(OSError())


def test_scheduled_daily_at_0330_utc() -> None:
    scheduler = MagicMock()
    turn_retention_tasks.schedule_turn_retention_tasks(scheduler)
    kwargs = scheduler.add_job.call_args.kwargs
    assert scheduler.add_job.call_args.args[0] is turn_retention_tasks.turn_retention_sweep
    assert kwargs["id"] == "turn_retention_sweep"
    assert kwargs["replace_existing"] is True
    trigger = kwargs["trigger"]
    fields = {f.name: str(f) for f in trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("3", "30")
    assert str(trigger.timezone) == "UTC"


def test_registered_with_the_leader_jobs() -> None:
    import tasks

    scheduler = MagicMock()
    tasks.register_scheduled_jobs(scheduler)
    ids = {c.kwargs.get("id") for c in scheduler.add_job.call_args_list}
    assert "turn_retention_sweep" in ids
    assert "schedule_turn_retention_tasks" in tasks.__all__
