"""``python -m src.cli.audit_export`` (#3166), against Postgres.

Event lines go to ``--output`` (stdout by default), the end line to stderr;
exit 0 complete, 3 incomplete, 2 bad arguments, 1 failure. An export that
writes rows stores one ``audit_export_read`` row (actor ``cli:audit-export``,
``via="cli"``); an empty window stores none.
"""

from __future__ import annotations

import io
import json
import random
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from cli import audit_export as cli  # noqa: E402
from models.auth import AuditLog  # noqa: E402
from services import audit_export  # noqa: E402
from services.audit_log_catalog import AUDIT_EXPORT_READ_ACTION  # noqa: E402


@pytest.fixture
def maker(async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> async_sessionmaker:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def _get_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr(audit_export, "get_db", _get_db)
    monkeypatch.setattr(cli, "get_db", _get_db)
    monkeypatch.setattr(audit_export, "SETTLE_SECONDS", 0)
    return factory


@pytest_asyncio.fixture
async def day(maker: async_sessionmaker) -> AsyncIterator[datetime]:
    """A day in 2003 for this test's rows, and its export read rows; deleted afterwards."""
    start = datetime(2003, 1, 1, tzinfo=UTC) + timedelta(days=random.randrange(3000))
    async with maker() as session:
        before = await session.scalar(select(func.coalesce(func.max(AuditLog.id), 0)))
    yield start
    async with maker() as session:
        await session.execute(
            delete(AuditLog).where(
                AuditLog.created_at >= start.replace(tzinfo=None),
                AuditLog.created_at < (start + timedelta(days=1)).replace(tzinfo=None),
            )
        )
        await session.execute(
            delete(AuditLog).where(
                AuditLog.action == AUDIT_EXPORT_READ_ACTION, AuditLog.id > before
            )
        )
        await session.commit()


async def _rows(maker: async_sessionmaker, start: datetime, count: int) -> list[int]:
    async with maker() as session:
        rows = [
            AuditLog(
                user_id="user-1",
                user_email="user-1@b.example",
                action="terms.accepted",
                resource="terms_acceptance:1",
                user_metadata={"version": "3"},
                created_at=(start + timedelta(minutes=m)).replace(tzinfo=None),
            )
            for m in range(count)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def _reads(maker: async_sessionmaker, since_id: int = 0) -> list[AuditLog]:
    async with maker() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == AUDIT_EXPORT_READ_ACTION, AuditLog.id > since_id)
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )


async def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await cli._main(cli._parse(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _window_args(start: datetime) -> list[str]:
    return [
        "--trail",
        "audit_logs",
        "--from",
        start.isoformat(),
        "--to",
        (start + timedelta(days=1)).isoformat(),
    ]


def _lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line]


async def _max_id(maker: async_sessionmaker) -> int:
    async with maker() as session:
        return int(await session.scalar(select(func.coalesce(func.max(AuditLog.id), 0))))


class TestExport:
    async def test_stdout_lines_end_on_stderr_and_one_read_row(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        ids = await _rows(maker, day, 3)
        before = await _max_id(maker)
        code, out, err = await _run(_window_args(day))
        assert code == 0
        events = _lines(out)
        assert [int(event["id"]) for event in events] == ids
        assert all(event["type"] == "event" and event["cursor"] for event in events)
        assert all(event["schema"] == "kagura-audit-event/1" for event in events)
        assert "@" not in out
        (end,) = _lines(err)
        assert end == {
            "type": "end",
            "window_end": audit_export.iso_utc(day + timedelta(days=1)),
            "next_cursor": None,
            "complete": True,
            "rows": 3,
        }
        (read,) = await _reads(maker, before)
        assert read.user_id == "cli:audit-export"
        assert read.user_email == "cli:audit-export"
        assert read.resource == "audit_export:audit_logs"
        assert read.user_metadata["via"] == "cli"
        assert read.user_metadata["cursor_given"] is False
        assert read.user_metadata["to"] == end["window_end"]

    async def test_output_file_and_incomplete_then_resume(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        ids = await _rows(maker, day, 5)
        before = await _max_id(maker)
        target = tmp_path / "audit.jsonl"
        code, out, err = await _run(
            [*_window_args(day), "--max-rows", "3", "--output", str(target)]
        )
        assert code == 3
        assert out == ""
        first = _lines(target.read_text())
        assert [int(event["id"]) for event in first] == ids[:3]
        (end,) = _lines(err)
        assert end["complete"] is False and end["next_cursor"] == first[-1]["cursor"]

        code, out, err = await _run(
            [*_window_args(day), "--max-rows", "3", "--cursor", end["next_cursor"]]
        )
        assert code == 0
        assert [int(event["id"]) for event in _lines(out)] == ids[3:]
        reads = await _reads(maker, before)
        assert [read.user_metadata["cursor_given"] for read in reads] == [False, True]

    async def test_empty_window_writes_no_read_row(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        before = await _max_id(maker)
        code, out, err = await _run(_window_args(day))
        assert code == 0
        assert out == ""
        (end,) = _lines(err)
        assert end["rows"] == 0 and end["complete"] is True
        assert await _reads(maker, before) == []


class TestOutputFile:
    """``--output`` never loses lines already exported: a resume appends, a fresh
    run refuses a non-empty file, and a refused run leaves the file as it was."""

    async def _first_page(
        self, maker: async_sessionmaker, day: datetime, target: Path
    ) -> tuple[list[int], str, str]:
        ids = await _rows(maker, day, 5)
        code, _, err = await _run([*_window_args(day), "--max-rows", "3", "--output", str(target)])
        assert code == 3
        (end,) = _lines(err)
        return ids, end["next_cursor"], target.read_text()

    async def test_resume_into_the_same_file_appends(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        target = tmp_path / "audit.jsonl"
        ids, cursor, _ = await self._first_page(maker, day, target)
        code, out, _ = await _run(
            [*_window_args(day), "--max-rows", "3", "--cursor", cursor, "--output", str(target)]
        )
        assert code == 0
        assert out == ""
        assert [int(event["id"]) for event in _lines(target.read_text())] == ids

    async def test_fresh_run_refuses_a_non_empty_file(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        target = tmp_path / "audit.jsonl"
        _, _, written = await self._first_page(maker, day, target)
        before = await _max_id(maker)
        code, _, err = await _run([*_window_args(day), "--output", str(target)])
        assert code == 2
        assert "not empty" in err
        assert target.read_text() == written
        assert await _reads(maker, before) == []

    async def test_fresh_run_writes_into_an_empty_file(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        ids = await _rows(maker, day, 2)
        target = tmp_path / "audit.jsonl"
        target.write_text("")
        code, _, _ = await _run([*_window_args(day), "--output", str(target)])
        assert code == 0
        assert [int(event["id"]) for event in _lines(target.read_text())] == ids

    @pytest.mark.parametrize(
        "extra",
        [
            ["--cursor", "garbage"],
            ["--max-rows", "0"],
            ["--workspace", "11111111-1111-1111-1111-111111111111"],
        ],
        ids=["bad-cursor", "max-rows-0", "workspace-with-audit-logs"],
    )
    async def test_refused_resume_leaves_the_file(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path, extra: list[str]
    ) -> None:
        target = tmp_path / "audit.jsonl"
        _, cursor, written = await self._first_page(maker, day, target)
        argv = [*_window_args(day), "--output", str(target)]
        if extra[0] != "--cursor":
            argv += ["--cursor", cursor]
        code, _, _ = await _run([*argv, *extra])
        assert code == 2
        assert target.read_text() == written

    async def test_failed_resume_leaves_the_file(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        target = tmp_path / "audit.jsonl"
        _, cursor, written = await self._first_page(maker, day, target)

        async def broken(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("database gone")

        with patch.object(audit_export, "has_rows", broken):
            code, _, _ = await _run(
                [*_window_args(day), "--cursor", cursor, "--output", str(target)]
            )
        assert code == 1
        assert target.read_text() == written

    async def test_resume_refuses_a_file_ending_in_a_partial_line(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        target = tmp_path / "audit.jsonl"
        _, cursor, written = await self._first_page(maker, day, target)
        target.write_text(written + '{"type":"ev')
        before = await _max_id(maker)
        code, _, err = await _run([*_window_args(day), "--cursor", cursor, "--output", str(target)])
        assert code == 2
        assert "complete line" in err
        assert target.read_text() == written + '{"type":"ev'
        assert await _reads(maker, before) == []

    async def test_run_refuses_a_file_another_export_writes(
        self, maker: async_sessionmaker, day: datetime, tmp_path: Path
    ) -> None:
        """Two runs on one file: the second is refused and writes nothing."""
        await _rows(maker, day, 2)
        target = tmp_path / "audit.jsonl"
        before = await _max_id(maker)
        with cli._open_output(str(target), resume=False):
            code, _, err = await _run([*_window_args(day), "--output", str(target)])
        assert code == 2
        assert "another export" in err
        assert target.read_text() == ""
        assert await _reads(maker, before) == []


class TestOpenOutput:
    """``--output`` is locked for the run before its size is read (PR #3181 review)."""

    def test_second_fresh_open_of_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "audit.jsonl"
        with cli._open_output(str(target), resume=False) as first:
            first.write("line\n")
            first.flush()
            with pytest.raises(cli._OutputRefused, match="another export"):
                cli._open_output(str(target), resume=False)
        assert target.read_text() == "line\n"

    def test_resume_while_another_run_writes_is_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "audit.jsonl"
        target.write_text("line\n")
        with cli._open_output(str(target), resume=True):
            with pytest.raises(cli._OutputRefused, match="another export"):
                cli._open_output(str(target), resume=True)
        assert target.read_text() == "line\n"

    def test_lock_is_released_when_the_run_closes_the_file(self, tmp_path: Path) -> None:
        target = tmp_path / "audit.jsonl"
        with cli._open_output(str(target), resume=False) as first:
            first.write("line\n")
        with cli._open_output(str(target), resume=True) as second:
            second.write("more\n")
        assert target.read_text() == "line\nmore\n"

    def test_fresh_open_never_truncates(self, tmp_path: Path) -> None:
        """The size is read after the open: a file filled in between is refused, not emptied."""
        target = tmp_path / "audit.jsonl"
        target.write_text("")
        real_open = cli.os.open

        def filled_meanwhile(path: Any, flags: int, mode: int = 0o777) -> int:
            fd = real_open(path, flags, mode)
            Path(path).write_text("rows of another run\n")
            return fd

        with patch.object(cli.os, "open", filled_meanwhile):
            with pytest.raises(cli._OutputRefused, match="not empty"):
                cli._open_output(str(target), resume=False)
        assert target.read_text() == "rows of another run\n"


class TestExitCodes:
    async def test_bad_cursor_is_a_usage_error(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        await _rows(maker, day, 1)
        before = await _max_id(maker)
        code, out, err = await _run([*_window_args(day), "--cursor", "garbage"])
        assert code == 2
        assert "cursor" in err
        assert await _reads(maker, before) == []

    async def test_workspace_with_audit_logs_is_a_usage_error(
        self, maker: async_sessionmaker, day: datetime
    ) -> None:
        code, _, err = await _run(
            [*_window_args(day), "--workspace", "11111111-1111-1111-1111-111111111111"]
        )
        assert code == 2
        assert "workspace_id" in err

    def test_argparse_refuses_naive_times_and_reversed_window(self) -> None:
        with pytest.raises(SystemExit) as caught:
            cli._parse(
                [
                    "--trail",
                    "audit_logs",
                    "--from",
                    "2026-01-01T00:00:00",
                    "--to",
                    "2026-01-02T00:00:00Z",
                ]
            )
        assert caught.value.code == 2
        with pytest.raises(SystemExit) as caught:
            cli._parse(
                [
                    "--trail",
                    "audit_logs",
                    "--from",
                    "2026-01-02T00:00:00Z",
                    "--to",
                    "2026-01-01T00:00:00Z",
                ]
            )
        assert caught.value.code == 2
        with pytest.raises(SystemExit):
            cli._parse(
                [
                    "--trail",
                    "nope",
                    "--from",
                    "2026-01-01T00:00:00Z",
                    "--to",
                    "2026-01-02T00:00:00Z",
                ]
            )

    async def test_failure_is_exit_1(self, maker: async_sessionmaker, day: datetime) -> None:
        async def broken(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("database gone")

        with patch.object(audit_export, "has_rows", broken):
            code, out, err = await _run(_window_args(day))
        assert code == 1
        assert "RuntimeError" in err
        assert out == ""
