"""``python -m src.cli.delegated_credentials``: read only, exit 1 when it lists.

The queries run on real rows in
``tests/integration/test_delegated_credentials_db.py``.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from cli import delegated_credentials as cli  # noqa: E402


async def _no_db():
    yield object()


def _run(argv: list[str], find: AsyncMock) -> int:
    with (
        patch.object(cli, "find_delegated_credentials", find),
        patch("db.base.get_db", _no_db),
        patch("cli._env_guard.require_settings"),
    ):
        return asyncio.run(cli._main(cli._parse(argv)))


def test_nothing_listed_exits_0(capsys):
    find = AsyncMock(return_value=[])
    assert _run([], find) == 0
    assert find.await_args.kwargs == {"before": None, "workspace_id": None}
    assert "credentials listed: 0" in capsys.readouterr().out


def test_listed_rows_exit_1_and_print_no_secret(capsys):
    ws = uuid4()
    row = cli.DelegatedCredential(
        "issued_by_other", ws, "member-1", "admin-1", "kagura_abcdefgh… (pub-1)"
    )
    find = AsyncMock(return_value=[row])
    assert _run(["--workspace", str(ws), "--before", "2026-12-06T00:00:00"], find) == 1
    assert find.await_args.kwargs == {
        "before": datetime(2026, 12, 6, tzinfo=UTC),
        "workspace_id": ws,
    }
    out = capsys.readouterr().out
    assert (
        f"issued_by_other workspace={ws} holder=member-1 issued_by=admin-1 "
        "credential=kagura_abcdefgh… (pub-1)"
    ) in out
    assert "credentials listed: 1" in out


def test_mark_needs_before(capsys):
    find = AsyncMock(return_value=[])
    mark = AsyncMock(return_value=0)
    with patch.object(cli, "mark_key_issuers", mark):
        assert _run(["--mark"], find) == 2
    mark.assert_not_awaited()
    find.assert_not_awaited()
    assert "--before" in capsys.readouterr().err


class _CommitOnly:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def test_mark_reads_issues_before_the_cutoff(capsys):
    db = _CommitOnly()

    async def _db():
        yield db

    find = AsyncMock(return_value=[])
    mark = AsyncMock(return_value=3)
    with (
        patch.object(cli, "find_delegated_credentials", find),
        patch.object(cli, "mark_key_issuers", mark),
        patch("db.base.get_db", _db),
        patch("cli._env_guard.require_settings"),
    ):
        code = asyncio.run(cli._main(cli._parse(["--mark", "--before", "2026-12-06T00:00:00"])))
    assert code == 0
    assert mark.await_args.kwargs == {"before": datetime(2026, 12, 6, tzinfo=UTC)}
    assert db.commits == 1
    assert "keys marked: 3" in capsys.readouterr().out
