"""The access decision on a synchronous session (#3407).

``auth.host_profile_access.host_profile_access_sync`` is the second form of the
reader and ``auth.session_grant.profile_access_sync`` the entry to it. The
outcomes themselves are in ``tests/auth/test_host_profile_access.py``.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from auth import host_profile_access as access
from auth import session_grant
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles

START = replace(SECOND, self_start=True)


class _Session:
    """A synchronous session that answers ``rows`` and records each call."""

    def __init__(
        self,
        rows: Mapping[str, str | None] | None = None,
        *,
        read_error: Exception | None = None,
        flush_error: Exception | None = None,
    ) -> None:
        self._rows = rows or {}
        self._read_error = read_error
        self._flush_error = flush_error
        self.calls: list[str] = []
        self.statements: list[Any] = []

    def flush(self) -> None:
        self.calls.append("flush")
        if self._flush_error is not None:
            raise self._flush_error

    @contextmanager
    def begin_nested(self) -> Iterator[None]:
        self.calls.append("begin_nested")
        yield

    def execute(self, statement: Any) -> Any:
        self.calls.append("execute")
        self.statements.append(statement)
        if self._read_error is not None:
            raise self._read_error
        rows = [
            SimpleNamespace(host_profile=profile, state=state)
            for profile, state in self._rows.items()
        ]
        return SimpleNamespace(all=lambda: rows)


def _ask(session: _Session, target: Any, user_id: Any = "u-1") -> str:
    db: Any = session
    return access.host_profile_access_sync(user_id, target, db=db)


@pytest.mark.parametrize(
    ("target", "profiles", "rows"),
    [
        ("default", (), {"second": "active"}),
        ("second", (), {"second": "active"}),
        ("third", (SECOND,), {"third": "active"}),
        ("listed", (LISTED,), {"listed": "active"}),
        ("default", (SECOND,), {}),
        ("second", (SECOND,), {}),
        ("second", (START,), {}),
        ("second", (SECOND,), {"second": "active"}),
        ("default", (SECOND,), {"default": "active", "second": "active"}),
        ("second", (START,), {"second": "ended"}),
        ("second", (SECOND, THIRD), {"third": "active"}),
        ("second", (START, THIRD), {"third": "active"}),
        ("default", (START,), {"second": "active"}),
        ("second", (SECOND,), {"second": "paused"}),
        ("second", (START,), {"second": None}),
        ("default", (SECOND,), {"gone": "active"}),
        ("default", (LISTED,), {}),
        ("", (SECOND,), {}),
    ],
)
def test_the_sync_reader_answers_as_the_decision_table(
    monkeypatch: pytest.MonkeyPatch, target: str, profiles: Any, rows: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    expected = access.decide_host_profile_access(target, profiles, rows)
    assert _ask(_Session(rows), target) == expected


@pytest.mark.parametrize(
    ("target", "profiles", "outcome"),
    [
        ("default", (), "allow"),
        ("second", (), "refuse"),
        ("listed", (LISTED,), "refuse"),
        ("nope", (SECOND,), "refuse"),
    ],
)
def test_the_settings_alone_answer_without_a_statement(
    monkeypatch: pytest.MonkeyPatch, target: str, profiles: Any, outcome: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    session = _Session()
    assert _ask(session, target) == outcome
    assert session.calls == []


@pytest.mark.parametrize("user_id", ["", None, 5])
def test_an_account_id_that_is_no_string_is_refused_without_a_read(
    monkeypatch: pytest.MonkeyPatch, user_id: Any
) -> None:
    use_profiles(monkeypatch, START)
    session = _Session()
    assert _ask(session, "second", user_id) == "refuse"
    assert session.calls == []


def test_a_failed_read_is_unavailable_and_logged_once(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    session = _Session(read_error=RuntimeError("no such table"))
    with capture_logs() as logs:
        assert _ask(session, "second") == "unavailable"
    assert logs == [
        {
            "event": "host_profile_access_read_failed",
            "log_level": "error",
            "error_type": "RuntimeError",
        }
    ]
    assert session.calls == ["flush", "begin_nested", "execute"]


def test_a_failed_flush_is_the_callers_error(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    session = _Session(flush_error=RuntimeError("pending write"))
    with capture_logs() as logs, pytest.raises(RuntimeError, match="pending write"):
        _ask(session, "second")
    assert (logs, session.calls) == ([], ["flush"])


async def test_both_readers_run_one_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    marker = object()
    asked: list[str] = []

    def _statement(user_id: str) -> Any:
        asked.append(user_id)
        return marker

    monkeypatch.setattr(access, "_rows_statement", _statement)
    session = _Session({"second": "active"})
    assert _ask(session, "second") == "allow"

    class _Async:
        async def execute(self, statement: Any) -> Any:
            return session.execute(statement)

    db: Any = _Async()
    assert await access._account_rows(db, "u-1") == {"second": "active"}
    assert session.statements == [marker, marker]
    assert asked == ["u-1", "u-1"]


def test_the_sync_reader_never_writes_and_opens_no_session() -> None:
    source = textwrap.dedent(inspect.getsource(access.host_profile_access_sync))
    called = [
        ast.unparse(node.func).rsplit(".", 1)[-1]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
    ]
    assert not {"add", "add_all", "commit", "_insert_statement", "_access_db"} & set(called)
    assert called.count("flush") == 1


def test_the_sync_entry_is_keyword_only_and_no_coroutine(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = session_grant.profile_access_sync
    parameters = inspect.signature(entry).parameters
    for name in ("host_profile", "db"):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is inspect.Parameter.empty
    assert not inspect.iscoroutinefunction(entry)

    asked: list[Any] = []

    def _reader(user_id: str, host_profile: str, *, db: Any) -> str:
        asked.append((user_id, host_profile, db))
        return "start"

    monkeypatch.setattr(session_grant, "host_profile_access_sync", _reader)
    db: Any = object()
    assert entry("u-1", host_profile="second", db=db) == "start"
    assert asked == [("u-1", "second", db)]
