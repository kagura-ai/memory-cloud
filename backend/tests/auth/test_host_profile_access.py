"""The decision which host profiles an account may use (#3385). No database.

``auth.host_profile_access`` holds one decision table, one reader and one
writer of ``account_host_profiles``. The rows against real PostgreSQL are in
``tests/integration/test_host_profile_access_db.py``. No test here may open the
application's session: ``_access_db`` is replaced or ``db`` is passed.
"""

from __future__ import annotations

import ast
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from sqlalchemy.dialects import postgresql

from auth import host_profile_access as access
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles

SRC = Path(__file__).resolve().parents[2] / "src"
MODULE = SRC / "auth" / "host_profile_access.py"

SIGNUP = replace(SECOND, self_signup=True)
START = replace(SECOND, self_start=True)
LISTED_OPEN = replace(LISTED, self_signup=True, self_start=True)


class _FakeAccessDb:
    """Stands in for the reader's own session; counts opens and closes."""

    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    def __call__(self) -> Any:
        @asynccontextmanager
        async def _cm():
            self.opened += 1
            try:
                yield object()
            finally:
                self.closed += 1

        return _cm()


@pytest.fixture
def own_db(monkeypatch) -> _FakeAccessDb:
    fake = _FakeAccessDb()
    monkeypatch.setattr(access, "_access_db", fake)
    return fake


def _rows(monkeypatch, result: dict[str, str] | Exception) -> AsyncMock:
    stub = (
        AsyncMock(side_effect=result)
        if isinstance(result, Exception)
        else AsyncMock(return_value=result)
    )
    monkeypatch.setattr(access, "_account_rows", stub)
    return stub


class _CallersSession:
    """A session whose flushes and SAVEPOINTs are counted."""

    def __init__(self, flush_error: Exception | None = None) -> None:
        self.flush_error = flush_error
        self.flushes = 0
        self.savepoints = 0
        self.rolled_back = 0

    async def flush(self) -> None:
        self.flushes += 1
        if self.flush_error is not None:
            raise self.flush_error

    def begin_nested(self) -> Any:
        @asynccontextmanager
        async def _cm():
            self.savepoints += 1
            try:
                yield
            except Exception:
                self.rolled_back += 1
                raise

        return _cm()


# ---------------------------------------------------------------- the table


@pytest.mark.parametrize(
    ("target", "profiles", "rows", "outcome"),
    [
        # Nothing configured: the default profile is open, whatever the rows say.
        ("default", (), None, "allow"),
        ("default", (), {}, "allow"),
        ("default", (), {"second": "active"}, "allow"),
        ("second", (), None, "refuse"),
        ("second", (), {"second": "active"}, "refuse"),
        # Not the id of an enabled entry.
        ("third", (SECOND,), {"third": "active"}, "refuse"),
        ("listed", (LISTED_OPEN,), None, "refuse"),
        ("listed", (LISTED_OPEN,), {"listed": "active"}, "refuse"),
        # A new account.
        ("default", (SECOND,), None, "allow"),
        ("second", (SECOND,), None, "refuse"),
        ("second", (SIGNUP,), None, "allow"),
        # No row at all.
        ("default", (SECOND,), {}, "allow"),
        ("second", (SECOND,), {}, "refuse"),
        ("second", (START,), {}, "start"),
        # A row for the profile.
        ("second", (SECOND,), {"second": "active"}, "allow"),
        ("default", (SECOND,), {"default": "active", "second": "active"}, "allow"),
        ("second", (START,), {"second": "ended"}, "refuse"),
        ("default", (SECOND,), {"default": "ended"}, "refuse"),
        # Rows of other profiles only.
        ("second", (SECOND, THIRD), {"third": "active"}, "refuse"),
        ("second", (START, THIRD), {"third": "active"}, "start"),
        ("default", (START,), {"second": "active"}, "refuse"),
        ("second", (START,), {"default": "active"}, "start"),
        # A state this release does not know.
        ("second", (SECOND,), {"second": "paused"}, "refuse"),
        # A row without a state is a row all the same.
        ("second", (START,), {"second": None}, "refuse"),
        ("default", (SECOND,), {"default": None}, "refuse"),
        # A row of a profile that is no longer configured counts.
        ("default", (SECOND,), {"gone": "active"}, "refuse"),
        # Listed, not enabled: "configured" all the same.
        ("default", (LISTED_OPEN,), {}, "allow"),
        ("default", (LISTED_OPEN,), {"listed": "active"}, "refuse"),
        # Not a profile id.
        ("", (SECOND,), {}, "refuse"),
        (None, (SECOND,), {}, "refuse"),
    ],
)
def test_the_decision_table(target, profiles, rows, outcome) -> None:
    assert access.decide_host_profile_access(target, profiles, rows) == outcome


# ---------------------------------------------------------------- the reader


@pytest.mark.asyncio
async def test_no_profile_configured_allows_without_a_session(monkeypatch, own_db) -> None:
    use_profiles(monkeypatch)
    assert await access.host_profile_access("u", "default") == "allow"
    use_profiles(monkeypatch, LISTED)
    assert await access.host_profile_access("u", "listed") == "refuse"
    assert await access.host_profile_access("u", "second") == "refuse"
    assert own_db.opened == 0


@pytest.mark.asyncio
async def test_a_new_account_is_decided_without_a_session(monkeypatch, own_db) -> None:
    use_profiles(monkeypatch, SECOND)
    assert await access.host_profile_access(None, "default") == "allow"
    assert await access.host_profile_access(None, "second") == "refuse"
    use_profiles(monkeypatch, SIGNUP)
    assert await access.host_profile_access(None, "second") == "allow"
    assert own_db.opened == 0


@pytest.mark.asyncio
async def test_an_empty_account_id_is_refused(monkeypatch, own_db) -> None:
    """Never read as a new account."""
    use_profiles(monkeypatch, SIGNUP)
    assert await access.host_profile_access("", "second") == "refuse"
    assert await access.host_profile_access("", "default") == "refuse"
    assert own_db.opened == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["", 7])
async def test_the_first_row_comes_before_the_account_id(monkeypatch, own_db, user_id) -> None:
    """Nothing configured: the default profile is open to every account."""
    use_profiles(monkeypatch)
    assert await access.host_profile_access(user_id, "default") == "allow"
    assert await access.host_profile_access(user_id, "second") == "refuse"
    use_profiles(monkeypatch, LISTED)
    assert await access.host_profile_access(user_id, "default") == "refuse"
    assert own_db.opened == 0


@pytest.mark.asyncio
async def test_an_existing_account_is_read_once_in_its_own_session(monkeypatch, own_db) -> None:
    use_profiles(monkeypatch, SECOND)
    stub = _rows(monkeypatch, {"second": "active"})
    assert await access.host_profile_access("u", "second") == "allow"
    assert (own_db.opened, own_db.closed) == (1, 1)
    assert stub.await_count == 1
    assert stub.await_args.args[1] == "u"
    assert await access.host_profile_access("u", "default") == "refuse"
    assert (own_db.opened, own_db.closed) == (2, 2)


@pytest.mark.asyncio
async def test_the_callers_session_is_read_in_a_savepoint(monkeypatch, own_db) -> None:
    use_profiles(monkeypatch, SECOND)
    stub = _rows(monkeypatch, {"second": "active"})
    session = _CallersSession()
    outcome = await access.host_profile_access("u", "second", db=session)  # type: ignore[arg-type]
    assert outcome == "allow"
    assert (session.flushes, session.savepoints) == (1, 1)
    assert stub.await_args.args[0] is session
    assert own_db.opened == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("callers_session", [False, True])
async def test_a_failed_read_is_unavailable(monkeypatch, own_db, callers_session) -> None:
    use_profiles(monkeypatch, SECOND)
    _rows(monkeypatch, RuntimeError("marker-message"))
    session = _CallersSession() if callers_session else None
    with structlog.testing.capture_logs() as logs:
        outcome = await access.host_profile_access(
            "marker-account",
            "second",
            db=session,  # type: ignore[arg-type]
        )
    assert outcome == "unavailable"
    (entry,) = [e for e in logs if e["event"] == "host_profile_access_read_failed"]
    assert entry == {
        "event": "host_profile_access_read_failed",
        "log_level": "error",
        "error_type": "RuntimeError",
    }
    if session is not None:
        assert session.rolled_back == 1


@pytest.mark.asyncio
async def test_the_callers_failing_flush_is_not_a_failed_read(monkeypatch, own_db) -> None:
    use_profiles(monkeypatch, SECOND)
    stub = _rows(monkeypatch, {"second": "active"})
    session = _CallersSession(flush_error=RuntimeError("the caller's"))
    with structlog.testing.capture_logs() as logs:
        with pytest.raises(RuntimeError, match="the caller's"):
            await access.host_profile_access("u", "second", db=session)  # type: ignore[arg-type]
    assert logs == []
    assert session.savepoints == 0
    stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_callers_session_is_untouched_when_the_settings_decide(monkeypatch) -> None:
    use_profiles(monkeypatch)
    session = _CallersSession()
    outcome = await access.host_profile_access("u", "default", db=session)  # type: ignore[arg-type]
    assert outcome == "allow"
    assert (session.flushes, session.savepoints) == (0, 0)


# ---------------------------------------------------------------- the writer


def _functions() -> dict[str, ast.AST]:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _called_names(node: ast.AST) -> list[str]:
    names = []
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            target = call.func
            if isinstance(target, ast.Attribute):
                names.append(target.attr)
            elif isinstance(target, ast.Name):
                names.append(target.id)
    return names


def test_the_reader_never_writes() -> None:
    functions = _functions()
    inserting = [name for name, node in functions.items() if "pg_insert" in _called_names(node)]
    assert inserting == ["_insert_statement"]
    assert MODULE.read_text(encoding="utf-8").count("pg_insert(") == 1
    for name in ("host_profile_access", "_read_rows", "_account_rows"):
        called = _called_names(functions[name])
        assert not {"add", "add_all", "commit", "_insert_statement"} & set(called)
        # Only what the caller itself has pending, before the read.
        assert called.count("flush") == (1 if name == "host_profile_access" else 0)
    # The writer's caller commits.
    assert not {"commit", "flush"} & set(_called_names(functions["add_account_host_profile"]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_id", "profile_id", "via"),
    [
        ("u", "second", "implicit"),
        ("u", "second", "gift"),
        ("", "second", "start"),
        (None, "second", "start"),
        ("u", "default", "signup"),
        ("u", "default", "start"),
        ("u", "third", "start"),
        ("u", "", "start"),
        ("u", None, "operator"),
    ],
)
async def test_the_writer_refuses_before_any_statement(
    monkeypatch, user_id, profile_id, via
) -> None:
    use_profiles(monkeypatch, SECOND)
    db = MagicMock()
    db.execute = AsyncMock()
    with pytest.raises(ValueError):
        await access.add_account_host_profile(db, user_id, profile_id, via=via)
    db.execute.assert_not_awaited()


def _sql(user_id: str, profile_id: str, via: str) -> str:
    statement = access._insert_statement(user_id, profile_id, via)
    return " ".join(
        str(
            statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        ).split()
    )


@pytest.mark.parametrize("via", ["start", "operator"])
def test_the_statement_for_a_start_carries_the_implicit_row(via: str) -> None:
    sql = _sql("u", "second", via)
    assert sql.count("UNION ALL") == 1
    first, second = sql.split("UNION ALL")
    assert "NOT (EXISTS" in first
    assert "'default'" in first
    assert "'implicit'" in first
    assert "'second'" in second
    assert f"'{via}'" in second
    assert "ON CONFLICT (user_id, host_profile) DO NOTHING" in sql


@pytest.mark.parametrize(("profile_id", "via"), [("second", "signup"), ("default", "operator")])
def test_the_statement_for_a_signup_or_the_default_profile_is_one_row(
    profile_id: str, via: str
) -> None:
    sql = _sql("u", profile_id, via)
    assert "UNION ALL" not in sql
    assert "'implicit'" not in sql
    assert "ON CONFLICT (user_id, host_profile) DO NOTHING" in sql


# ---------------------------------------------------------------- no caller


def _names(path: Path) -> set[str]:
    """Identifiers, attributes, imported names and string constants of a file."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.update(node.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            found.update((node.module or "").split("."))
        elif isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            found.add(node.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
    return found


def test_nothing_calls_the_decision_or_the_writer_yet() -> None:
    """The change that wires the decision removes this test."""
    guarded = {
        "decide_host_profile_access",
        "host_profile_access",
        "add_account_host_profile",
        "AccountHostProfile",
    }
    allowed = {
        MODULE,
        SRC / "models" / "account_host_profile.py",
        SRC / "models" / "__init__.py",
    }
    naming = {
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if path not in allowed and guarded & _names(path)
    }
    assert naming == set()


def test_the_module_does_not_name_the_session_grant() -> None:
    """Granting a session and this decision are not connected in this release."""
    assert "SessionGrant" not in MODULE.read_text(encoding="utf-8")
    grant = SRC / "auth" / "session_grant.py"
    assert "host_profile_access" not in _names(grant)
