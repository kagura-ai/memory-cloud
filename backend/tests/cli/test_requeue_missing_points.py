"""#3317: ``python -m src.cli.requeue_missing_points`` (parse and report)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from cli import _oneshot
from cli import requeue_missing_points as cli
from tasks.missing_points import ContextReport, MissingPoints


def test_one_target_is_required():
    with pytest.raises(SystemExit):
        cli._parse([])
    with pytest.raises(SystemExit):
        cli._parse(["--all", "--context", str(uuid4())])


def test_resume_and_limit_go_with_all():
    context = uuid4()
    args = cli._parse(["--all", "--after", str(context), "--limit", "5"])
    assert (args.after, args.limit, args.context) == (context, 5, None)
    with pytest.raises(SystemExit):
        cli._parse(["--context", str(uuid4()), "--after", str(context)])
    with pytest.raises(SystemExit):
        cli._parse(["--all", "--limit", "0"])


def test_the_defaults_only_report():
    args = cli._parse(["--all"])
    assert (args.apply, args.show_ids, args.include_migrating) == (False, False, False)
    assert args.store_was_lost is False


def test_the_plan_report(capsys):
    first, second, third = uuid4(), uuid4(), uuid4()
    ids = [uuid4(), uuid4()]
    cli._print_report(
        MissingPoints(
            dry_run=True,
            contexts=4,
            rows=12,
            missing=3,
            changed=1,
            not_embedded=2,
            resource_rows_left=5,
            erasure_contexts=1,
            reports=[
                ContextReport(first, rows=10, missing=2, missing_ids=ids),
                ContextReport(second, rows=2, missing=1, absent_collection="kagura_memories_x_8"),
                ContextReport(third, left="erasure"),
            ],
        )
    )
    assert capsys.readouterr().out.splitlines() == [
        f"context {first}  missing 2 of 10",
        f"  {ids[0]}",
        f"  {ids[1]}",
        f"context {second}  missing 1 of 2",
        "  the collection kagura_memories_x_8 does not exist",
        f"context {third}  left: an account erasure is working on it",
        "contexts            4",
        "embedded_rows       12",
        "missing             3",
        "changed             1",
        "not_embedded        2",
        "resource_rows_left  5",
        "managed_contexts    0",
        "erasure_contexts    1",
        "migrating_contexts  0",
    ]


def test_the_applied_report_ends_with_a_resume_line_when_stopped(capsys):
    context, last = uuid4(), uuid4()
    cli._print_report(
        MissingPoints(
            dry_run=False,
            missing=2,
            reports=[ContextReport(context, rows=9, missing=2)],
            last_context=last,
            stopped="limit",
        )
    )
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"context {context}  requeued 2 of 9"
    assert "requeued            2" in out
    assert out[-1] == f"resume              --after {last}"


@pytest.fixture
def scaffold(monkeypatch) -> None:
    async def one_session():
        yield MagicMock()

    monkeypatch.setattr(_oneshot, "get_db", one_session)
    monkeypatch.setattr(_oneshot, "require_settings", lambda: None)
    monkeypatch.setattr(cli, "configure_logging", lambda level: None)


@pytest.mark.parametrize(
    ("argv", "missing", "dry_runs"),
    [
        (["--all"], 2, [True]),
        (["--all", "--apply", "--yes"], 2, [True, False]),
        (["--all", "--apply", "--yes"], 0, [True]),
    ],
)
async def test_nothing_is_written_without_apply(scaffold, capsys, argv, missing, dry_runs):
    async def run(db, *, dry_run, **kwargs):
        return MissingPoints(dry_run=dry_run, missing=missing)

    with patch.object(cli, "run_missing_points", AsyncMock(side_effect=run)) as worker:
        assert await cli._main(cli._parse([*argv, "--show-ids"])) == 0

    assert [call.kwargs["dry_run"] for call in worker.await_args_list] == dry_runs
    assert all(call.kwargs["with_ids"] for call in worker.await_args_list)
    out = capsys.readouterr().out
    assert ("dry run — pass --apply to write" in out) is (argv == ["--all"])
    assert ("re-queued 2 memory row(s)" in out) is (dry_runs == [True, False])


@pytest.mark.parametrize(
    ("argv", "code", "dry_runs"),
    [
        (["--all"], 0, [True]),
        (["--all", "--apply", "--yes"], 1, [True]),
        (["--all", "--limit", "2", "--apply"], 1, [True]),  # refused before the prompt
        (["--all", "--apply", "--yes", "--store-was-lost"], 0, [True, False]),
    ],
)
async def test_an_empty_store_is_refused_unless_it_was_lost(scaffold, capsys, argv, code, dry_runs):
    async def run(db, *, dry_run, **kwargs):
        return MissingPoints(dry_run=dry_run, rows=21, missing=21)

    with patch.object(cli, "run_missing_points", AsyncMock(side_effect=run)) as worker:
        assert await cli._main(cli._parse(argv)) == code

    assert [call.kwargs["dry_run"] for call in worker.await_args_list] == dry_runs
    lost = "--store-was-lost" in argv
    assert all(call.kwargs["store_was_lost"] is lost for call in worker.await_args_list)
    captured = capsys.readouterr()
    assert ("error: nothing was changed: " in captured.err) is (code == 1)
    assert ("--apply will refuse: " in captured.out) is (argv == ["--all"])
