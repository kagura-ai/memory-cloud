"""#3098: the daily catch-up job of the mark for stored turns — switches,
single-flight, failure and scheduling."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tasks import turn_mark_catch_up_tasks
from tasks.job_runs import job_failed
from tasks.user_fact_backfill import TurnMarkCatchUp
from tests.tasks.conftest import mock_get_db_factory


def _single_flight(acquired: bool):
    @asynccontextmanager
    async def _cm(_key):
        yield acquired

    return _cm


def _switches(enabled: bool = True, mark: bool = True):
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(
        patch.object(
            turn_mark_catch_up_tasks,
            "get_settings",
            return_value=SimpleNamespace(turn_mark_catch_up_enabled=enabled),
        )
    )
    stack.enter_context(
        patch("services.user_fact_mark.mark_enabled", return_value=mark),
    )
    return stack


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "mark", "reason"),
    [(False, True, "disabled"), (False, False, "disabled"), (True, False, "mark_off")],
)
async def test_a_switch_off_skips(enabled, mark, reason) -> None:
    with (
        _switches(enabled, mark),
        patch.object(turn_mark_catch_up_tasks, "run_turn_mark_catch_up", new=AsyncMock()) as run,
        patch.object(turn_mark_catch_up_tasks, "logger") as log,
    ):
        assert await turn_mark_catch_up_tasks.turn_mark_catch_up() == {"skipped": 1}
    run.assert_not_awaited()
    assert log.info.call_args.args == ("turn_mark_catch_up_skipped",)
    assert log.info.call_args.kwargs == {"reason": reason}


@pytest.mark.asyncio
async def test_a_held_lock_skips() -> None:
    with (
        _switches(),
        patch.object(turn_mark_catch_up_tasks, "single_flight", _single_flight(False)),
        patch.object(turn_mark_catch_up_tasks, "run_turn_mark_catch_up", new=AsyncMock()) as run,
    ):
        assert await turn_mark_catch_up_tasks.turn_mark_catch_up() == {"skipped": 1}
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_run_returns_its_counts() -> None:
    result = TurnMarkCatchUp(contexts=2, waiting=9, judged=7, marked=3)
    with (
        _switches(),
        patch.object(turn_mark_catch_up_tasks, "single_flight", _single_flight(True)),
        patch.object(turn_mark_catch_up_tasks, "get_db", mock_get_db_factory(MagicMock())),
        patch.object(
            turn_mark_catch_up_tasks, "run_turn_mark_catch_up", new=AsyncMock(return_value=result)
        ),
    ):
        counts = await turn_mark_catch_up_tasks.turn_mark_catch_up()
    assert counts == {
        "contexts": 2,
        "blocked": 0,
        "waiting": 9,
        "judged": 7,
        "marked": 3,
        "failed": 0,
        "capped_workspaces": 0,
        "judge_failing_contexts": 0,
        "vector_store_contexts": 0,
        "truncated": 0,
        "stopped_no_provider": 0,
        "stopped_mark_off": 0,
    }
    # The job-run recorder publishes every key as it is.
    from tasks.job_runs import sanitize_counts

    assert sanitize_counts(counts) == counts


@pytest.mark.asyncio
async def test_an_exception_returns_job_failed() -> None:
    with (
        _switches(),
        patch.object(turn_mark_catch_up_tasks, "single_flight", _single_flight(True)),
        patch.object(turn_mark_catch_up_tasks, "get_db", mock_get_db_factory(MagicMock())),
        patch.object(
            turn_mark_catch_up_tasks, "run_turn_mark_catch_up", new=AsyncMock(side_effect=OSError())
        ),
    ):
        assert await turn_mark_catch_up_tasks.turn_mark_catch_up() == job_failed(OSError())


def test_scheduled_daily_at_0230_utc() -> None:
    scheduler = MagicMock()
    turn_mark_catch_up_tasks.schedule_turn_mark_catch_up_tasks(scheduler)
    kwargs = scheduler.add_job.call_args.kwargs
    assert scheduler.add_job.call_args.args[0] is turn_mark_catch_up_tasks.turn_mark_catch_up
    assert kwargs["id"] == "turn_mark_catch_up"
    assert kwargs["replace_existing"] is True
    trigger = kwargs["trigger"]
    fields = {f.name: str(f) for f in trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("2", "30")
    assert str(trigger.timezone) == "UTC"


def test_registered_with_the_leader_jobs() -> None:
    import tasks

    scheduler = MagicMock()
    tasks.register_scheduled_jobs(scheduler)
    ids = [c.kwargs.get("id") for c in scheduler.add_job.call_args_list]
    assert "turn_mark_catch_up" in ids
    assert "schedule_turn_mark_catch_up_tasks" in tasks.__all__
