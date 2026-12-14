"""Export an audit trail as JSON lines (#3166).

Writes the rows of one trail (``audit_logs``, ``operation_history`` or
``access_events``) in a time window as ``kagura-audit-event/1`` lines, oldest
first, one JSON object per line. Runs where the API runs (same env:
DATABASE_URL, AUDIT_HMAC_KEY), e.g. inside the API container::

    python -m src.cli.audit_export --trail audit_logs \\
        --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z --output audit.jsonl
    python -m src.cli.audit_export --trail operation_history --workspace <uuid> \\
        --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z

Event lines go to ``--output`` (default: stdout). A run with ``--cursor``
appends to ``--output``; a run without one refuses a non-empty file, so a
resume into the same file keeps the pages already exported (with stdout, resume
with ``>>``). The file is locked for the run: a second run on it is refused.
Everything that can refuse a run is checked before the file is opened, and
the file is never truncated.

The closing line goes to stderr: ``{"type":"end","window_end":...,
"next_cursor":...,"complete":...,"rows":...}``. ``window_end`` is the end actually exported: at most ``--to``,
held back while a transaction that may still write into the window is open.
Start the next window there. When ``complete`` is false, ``--max-rows`` was
reached: run again with the same ``--from`` / ``--to`` and
``--cursor <next_cursor>``. Every event line carries its own ``cursor``, so an
interrupted run resumes from the last complete line.

An export that writes at least one row stores one ``audit_export_read`` row
in ``audit_logs`` (actor ``cli:audit-export``); an empty window stores none.

Exit codes: 0 complete · 3 incomplete (more rows: rerun with ``--cursor``) ·
2 bad arguments · 1 error.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import sys
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID

sys.path.insert(0, str(Path(__file__).parent.parent))

from cli._env_guard import require_settings  # noqa: E402
from cli._oneshot import add_log_level_argument, configure_logging  # noqa: E402
from db.base import get_db  # noqa: E402
from services import audit_export  # noqa: E402
from services.audit_envelope import TRAILS  # noqa: E402
from services.audit_log_catalog import AUDIT_CATEGORIES  # noqa: E402
from utils.exceptions import ValidationError  # noqa: E402

CLI_ACTOR = "cli:audit-export"

EXIT_COMPLETE = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3


def _zoned(value: str) -> datetime:
    """An ISO 8601 time with a zone (argparse type)."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 time: {value!r}") from None
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError(f"a zone is required (e.g. Z): {value!r}")
    try:
        parsed.astimezone(UTC)
    except OverflowError:
        raise argparse.ArgumentTypeError(f"out of range: {value!r}") from None
    return parsed


def _line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True) + "\n"


async def _record_read(window: audit_export.ExportWindow, args: argparse.Namespace) -> None:
    async with aclosing(get_db()) as gen:
        async for db in gen:
            await audit_export.record_export_read(
                db,
                window,
                actor_id=CLI_ACTOR,
                actor_email=CLI_ACTOR,
                via="cli",
                cursor_given=args.cursor is not None,
                max_rows=args.max_rows,
            )
            break


class _OutputRefused(Exception):
    """``--output`` cannot take this run's lines without losing earlier ones."""


def _open_output(path: str, *, resume: bool) -> TextIO:
    """Open ``--output`` without losing lines an earlier or a concurrent run wrote there.

    The file is opened for appending (created if missing, never truncated) and
    locked for the run (an exclusive ``flock``, released when the file is
    closed) before its size is read, so two runs cannot both find it empty. A
    resume (``--cursor``) appends onto a file that ends with a complete line;
    a fresh run writes only into a file that is empty.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _OutputRefused(
                f"{path} is being written by another export: wait for it to finish"
            ) from None
        size = os.fstat(fd).st_size
        if resume:
            if size:
                with open(path, "rb") as existing:
                    existing.seek(-1, 2)
                    if existing.read(1) != b"\n":
                        raise _OutputRefused(
                            f"{path} does not end with a complete line: cut it after the "
                            "last complete line and resume with that line's cursor"
                        )
        elif size:
            raise _OutputRefused(
                f"{path} is not empty: write a new export to a new file, or pass --cursor "
                "to append to it"
            )
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


async def export(
    args: argparse.Namespace,
    out: TextIO | None,
    err: TextIO,
) -> int:
    """Run one export; event lines to ``out`` (``--output`` when None), the end line to ``err``.

    Everything that can refuse the run (the window, ``--max-rows``, the cursor)
    is checked before ``--output`` is opened, so a refused run leaves the file
    as it was.

    Returns:
        The exit code.
    """
    window = await audit_export.open_window(
        args.trail,
        args.from_,
        args.to,
        workspace_id=args.workspace,
        categories=args.category,
    )
    audit_export.validate_max_rows(args.max_rows)
    after = (
        audit_export.decode_cursor(args.cursor, window.trail, start=window.start)
        if args.cursor is not None
        else None
    )
    if out is not None:
        return await _write(window, after, args, out, err)
    try:
        opened = _open_output(args.output, resume=args.cursor is not None)
    except _OutputRefused as exc:
        err.write(f"error: {exc}\n")
        return EXIT_USAGE
    except OSError as exc:
        err.write(f"error: cannot open {args.output}: {exc.strerror}\n")
        return EXIT_USAGE
    with opened:
        return await _write(window, after, args, opened, err)


async def _write(
    window: audit_export.ExportWindow,
    after: audit_export.Cursor | None,
    args: argparse.Namespace,
    out: TextIO,
    err: TextIO,
) -> int:
    if not await audit_export.has_rows(window, after=after):
        err.write(
            _line(
                await audit_export.end_line(
                    window, rows=0, last_cursor=None, max_rows=args.max_rows
                )
            )
        )
        return EXIT_COMPLETE

    # Fail closed: the read is stored before the first line is written.
    await _record_read(window, args)

    rows = 0
    last_cursor: str | None = None
    async for batch in audit_export.export_batches(
        window, after=after, max_rows=args.max_rows, include_query_hash=True
    ):
        for event in batch:
            out.write(_line(event))
        out.flush()
        rows += len(batch)
        last_cursor = batch[-1]["cursor"]
    end = await audit_export.end_line(
        window, rows=rows, last_cursor=last_cursor, max_rows=args.max_rows
    )
    err.write(_line(end))
    return EXIT_COMPLETE if end["complete"] else EXIT_INCOMPLETE


async def _main(
    args: argparse.Namespace, *, stdout: TextIO | None = None, stderr: TextIO | None = None
) -> int:
    err = stderr or sys.stderr
    configure_logging(args.log_level)
    require_settings()
    out = (stdout or sys.stdout) if args.output in (None, "-") else None
    try:
        return await export(args, out, err)
    except ValidationError as exc:
        err.write(f"error: {exc.message}\n")
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        err.write(f"error: {type(exc).__name__}: {exc}\n")
        return EXIT_ERROR


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--trail", required=True, choices=TRAILS)
    parser.add_argument(
        "--from",
        dest="from_",
        required=True,
        type=_zoned,
        help="rows at or after this time (ISO 8601 with a zone)",
    )
    parser.add_argument(
        "--to", required=True, type=_zoned, help="rows before this time (ISO 8601 with a zone)"
    )
    parser.add_argument(
        "--workspace",
        type=UUID,
        default=None,
        help="one workspace (operation_history and access_events only)",
    )
    parser.add_argument(
        "--category",
        action="append",
        choices=AUDIT_CATEGORIES,
        default=None,
        help="repeatable; only these audit_logs categories (audit_logs only)",
    )
    parser.add_argument("--cursor", default=None, help="resume after this cursor")
    parser.add_argument(
        "--max-rows",
        type=int,
        default=audit_export.DEFAULT_MAX_ROWS,
        help=f"rows per run, 1..{audit_export.MAX_ROWS_LIMIT} "
        f"(default {audit_export.DEFAULT_MAX_ROWS})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="file for the event lines (default or '-': stdout); with --cursor the lines "
        "are appended, without it the file must be missing or empty",
    )
    add_log_level_argument(parser)
    args = parser.parse_args(argv)
    if args.from_ >= args.to:
        parser.error("--from must be earlier than --to")
    return args


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(_parse())))
