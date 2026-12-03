"""``python -m src.cli.user_fact_backfill`` (#3068).

Plan by default, judge on ``--apply --yes``; ``--context`` is required. The
exit code tells "run it again later or go on from the resume line" (0) from
"something has to be fixed first" (1). The task is stubbed; it is tested in
``tests/services/test_user_fact_backfill.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from cli import user_fact_backfill as cli  # noqa: E402
from tasks.user_fact_backfill import BLOCKED_TEXT, STOPPED_TEXT, UserFactBackfill  # noqa: E402

_CTX = str(uuid4())
_LAST = datetime(2026, 10, 1, 8, 30, 0, 123456)


async def _no_db():
    yield object()


def _run(argv: list[str], task: AsyncMock) -> int:
    with (
        patch.object(cli, "run_user_fact_backfill", task),
        patch("cli._oneshot.get_db", _no_db),
    ):
        return asyncio.run(cli._main(cli._parse(argv)))


def _plan(**kw) -> UserFactBackfill:
    base = {"dry_run": True, "complete": True, "examined": 40, "due": 12, "planned": 12}
    base.update(kw)
    return UserFactBackfill(**base)


def _applied(**kw) -> UserFactBackfill:
    base = {
        "dry_run": False,
        "processed": 3,
        "marked": 1,
        "unmarked": 1,
        "failed": 1,
        "last_created_at": _LAST,
        "last_id": UUID(int=7),
    }
    base.update(kw)
    return UserFactBackfill(**base)


def test_default_is_a_read_only_plan_over_the_whole_range(capsys):
    task = AsyncMock(return_value=_plan())
    assert _run(["--context", _CTX], task) == 0
    (call,) = task.await_args_list
    assert str(call.args[1]) == _CTX
    assert call.kwargs == {
        "dry_run": True,
        "limit": 200,
        "resume": None,
        "reassert": False,
        "whole_range": True,
    }
    out = capsys.readouterr().out
    assert "memories read: 40" in out
    assert "not yet judged: 12" in out
    assert "this run judges: 12" in out
    assert "valid marks" not in out
    assert "dry run" in out


def test_apply_plans_up_to_the_limit_then_judges_and_prints_the_tally(capsys):
    task = AsyncMock(
        side_effect=[_plan(complete=False, planned=3), _applied()],
    )
    assert _run(["--context", _CTX, "--apply", "--yes", "--limit", "3"], task) == 0
    plan_call, apply_call = task.await_args_list
    assert plan_call.kwargs["dry_run"] is True and plan_call.kwargs["whole_range"] is False
    assert apply_call.kwargs["dry_run"] is False and apply_call.kwargs["limit"] == 3
    out = capsys.readouterr().out
    assert "processed 3 memory(s)" in out
    lines = out.splitlines()
    for line in [
        "marked          1",
        "unmarked        1",
        "unusable        0",
        "reasserted      0",
        "failed          1",
        "payload_failed  0",
        "skipped         0",
        "stopped         -",
        "finished        no",
        "resume          --resume 2026-10-01T08:30:00.123456Z,00000000-0000-0000-0000-000000000007",
    ]:
        assert line in lines
    # The planning pass is not complete: no partial count is printed as a total.
    assert "memories read" not in out and "not yet judged" not in out
    assert "error" not in capsys.readouterr().err


def test_a_plan_that_is_not_complete_prints_no_totals(capsys):
    task = AsyncMock(return_value=_plan(complete=False, planned=200))
    assert _run(["--context", _CTX], task) == 0
    out = capsys.readouterr().out
    assert "memories read" not in out and "not yet judged" not in out
    assert "this run judges: 200" in out


def test_a_finished_apply_prints_no_resume_line(capsys):
    task = AsyncMock(side_effect=[_plan(), _applied(complete=True)])
    assert _run(["--context", _CTX, "--apply", "--yes"], task) == 0
    out = capsys.readouterr().out
    assert "finished        yes" in out.splitlines()
    assert "resume" not in out


def test_a_blocked_plan_says_why_and_exits_0(capsys):
    task = AsyncMock(return_value=_plan(blocked="lane_off"))
    assert _run(["--context", _CTX], task) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == f"blocked: {BLOCKED_TEXT['lane_off']}"
    assert "dry run" not in out


def test_a_blocked_apply_judges_nothing_and_exits_1(capsys):
    task = AsyncMock(return_value=_plan(blocked="plan", complete=False, planned=0, due=0))
    assert _run(["--context", _CTX, "--apply", "--yes"], task) == 1
    assert len(task.await_args_list) == 1
    captured = capsys.readouterr()
    assert f"blocked: {BLOCKED_TEXT['plan']}" in captured.out
    assert captured.err.strip() == f"error: nothing was judged: {BLOCKED_TEXT['plan']}"


@pytest.mark.parametrize("blocked", ["lane_off", "context_off"])
def test_a_blocked_context_says_why(blocked, capsys):
    task = AsyncMock(return_value=_plan(blocked=blocked))
    assert _run(["--context", _CTX], task) == 0
    assert capsys.readouterr().out.splitlines()[-1] == f"blocked: {BLOCKED_TEXT[blocked]}"


def test_a_context_set_to_off_blocks_an_apply_with_exit_1(capsys):
    task = AsyncMock(return_value=_plan(blocked="context_off", complete=False, planned=0, due=0))
    assert _run(["--context", _CTX, "--apply", "--yes"], task) == 1
    captured = capsys.readouterr()
    assert "blocked: this context's user_fact_mark setting is off" in captured.out
    assert captured.err.strip() == (
        "error: nothing was judged: this context's user_fact_mark setting is off"
    )


def test_blocked_in_the_apply_pass_exits_1(capsys):
    task = AsyncMock(
        side_effect=[_plan(), _applied(blocked="mark_off", processed=0, marked=0, unmarked=0)]
    )
    assert _run(["--context", _CTX, "--apply", "--yes"], task) == 1
    captured = capsys.readouterr()
    assert f"blocked: {BLOCKED_TEXT['mark_off']}" in captured.out
    assert captured.err.strip() == f"error: nothing was judged: {BLOCKED_TEXT['mark_off']}"


@pytest.mark.parametrize(
    "stopped",
    ["no_provider", "mark_off", "lane_off", "context_off", "plan", "judge_failing", "vector_store"],
)
def test_a_run_that_stopped_for_a_cause_to_fix_exits_1(stopped, capsys):
    task = AsyncMock(side_effect=[_plan(), _applied(stopped=stopped)])
    assert _run(["--context", _CTX, "--apply", "--yes"], task) == 1
    captured = capsys.readouterr()
    assert f"stopped         {stopped}" in captured.out.splitlines()
    assert captured.err.strip() == (
        f"error: the run stopped early ({stopped}): {STOPPED_TEXT[stopped]}"
    )


@pytest.mark.parametrize("stopped", ["cap", None])
def test_the_cap_and_a_run_to_the_limit_exit_0(stopped, capsys):
    task = AsyncMock(side_effect=[_plan(), _applied(stopped=stopped)])
    assert _run(["--context", _CTX, "--apply", "--yes"], task) == 0
    assert "error" not in capsys.readouterr().err


def test_the_prompt_answered_no_exits_0(capsys):
    task = AsyncMock(return_value=_plan())
    with patch("builtins.input", return_value="n"):
        assert _run(["--context", _CTX, "--apply"], task) == 0
    assert len(task.await_args_list) == 1
    assert "Judge 12 memory(s)?" not in capsys.readouterr().out  # the prompt goes to input()


def test_the_prompt_names_what_happens():
    task = AsyncMock(return_value=_plan())
    with patch("builtins.input", return_value="n") as prompt:
        _run(["--context", _CTX, "--apply"], task)
    assert prompt.call_args.args[0].startswith("Judge 12 memory(s)?")


def test_the_printed_cursor_parses_back_to_the_row_it_names(capsys):
    task = AsyncMock(side_effect=[_plan(), _applied()])
    _run(["--context", _CTX, "--apply", "--yes"], task)
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("resume"))
    value = line.split("--resume ", 1)[1]
    assert cli._cursor(value) == (_LAST, UUID(int=7))
    resumed = AsyncMock(return_value=_plan())
    _run(["--context", _CTX, "--resume", value], resumed)
    assert resumed.await_args.kwargs["resume"] == (_LAST, UUID(int=7))


@pytest.mark.parametrize(
    "argv",
    [
        ["--resume", "2026-10-01T08:30:00Z"],
        ["--resume", "2026-10-01T08:30:00Z,not-an-id"],
        ["--resume", "yesterday,00000000-0000-0000-0000-000000000007"],
        ["--limit", "0"],
        [],
    ],
    ids=["no-id", "bad-id", "bad-time", "limit-0", "no-context"],
)
def test_usage_errors(argv):
    full = argv if argv == [] else ["--context", _CTX, *argv]
    with pytest.raises(SystemExit) as exc:
        cli._parse(full)
    assert exc.value.code == 2


def test_the_cursor_rejects_a_missing_part():
    with pytest.raises(argparse.ArgumentTypeError):
        cli._cursor("2026-10-01T08:30:00Z,")


def test_yes_without_apply_is_a_usage_error():
    task = AsyncMock(return_value=_plan())
    assert _run(["--context", _CTX, "--yes"], task) == 2
    task.assert_not_awaited()


def test_reassert_is_a_mode_of_its_own(capsys):
    task = AsyncMock(return_value=_plan(reassert=True, marked_before=5, planned=5))
    with patch("builtins.input", return_value="n") as prompt:
        assert _run(["--context", _CTX, "--reassert", "--apply"], task) == 0
    assert task.await_args.kwargs["reassert"] is True
    assert prompt.call_args.args[0].startswith("Re-assert the mark of 5 memory(s)?")
    out = capsys.readouterr().out
    assert "this run re-asserts: 5" in out
    assert "valid marks: 5" in out
    assert "this run judges" not in out


def test_an_error_from_the_task_exits_1(capsys):
    task = AsyncMock(side_effect=ValueError(f"context {_CTX} not found"))
    assert _run(["--context", _CTX], task) == 1
    assert capsys.readouterr().err.strip() == f"error: context {_CTX} not found"
