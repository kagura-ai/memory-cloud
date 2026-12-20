"""Unit tests for the migration helpers (#2300, #2240). No database."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from alembic import op
from db import migration_helpers
from db.migration_helpers import (
    DEFAULT_MIGRATION_LOCK_TIMEOUT,
    MIGRATION_LOCK_TIMEOUT_ENV,
    index_is_invalid,
    install_migration_lock_timeout,
    lock_timeout_statement,
    migration_lock_timeout,
    reapply_migration_lock_timeout,
    session_lock_timeout,
    validate_constraint,
)
from tests.migration_ast import offline_sql

ENV_PY = Path(__file__).resolve().parents[2] / "alembic" / "env.py"


def test_default_is_a_few_seconds() -> None:
    assert migration_lock_timeout({}) == DEFAULT_MIGRATION_LOCK_TIMEOUT == "5s"
    assert migration_lock_timeout({MIGRATION_LOCK_TIMEOUT_ENV: "  "}) == "5s"


@pytest.mark.parametrize("value", ["500", "500ms", "30s", "2min", "1h", "24d", " 10s "])
def test_a_duration_overrides_it(value: str) -> None:
    assert migration_lock_timeout({MIGRATION_LOCK_TIMEOUT_ENV: value}) == value.strip()


@pytest.mark.parametrize("value", ["0", "0s", "000ms"])
def test_zero_turns_it_off(value: str) -> None:
    assert migration_lock_timeout({MIGRATION_LOCK_TIMEOUT_ENV: value}) is None


@pytest.mark.parametrize(
    "value",
    [
        "5 s",
        "-1",
        "1.5s",
        "5sec",
        "500us",
        "off",
        "5s'; DROP TABLE api_keys; --",
        "5s;",
        # Non-ASCII digits, and values past PostgreSQL's int milliseconds.
        "\uff15s",
        "25d",
        "2147483648",
    ],
)
def test_anything_else_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match=MIGRATION_LOCK_TIMEOUT_ENV):
        migration_lock_timeout({MIGRATION_LOCK_TIMEOUT_ENV: value})


def test_statement_is_transaction_local_by_default() -> None:
    assert lock_timeout_statement("5s") == "SET LOCAL lock_timeout = '5s'"
    assert lock_timeout_statement("5s", local=False) == "SET lock_timeout = '5s'"


def test_statement_refuses_a_non_duration() -> None:
    with pytest.raises(ValueError):
        lock_timeout_statement("5s'; SELECT 1; --")


class _NoConnection:
    """Fails on any use: turned off means nothing touches the connection."""

    def __getattr__(self, name: str):
        raise AssertionError(f"connection.{name} used while turned off")


def test_turned_off_installs_nothing() -> None:
    install_migration_lock_timeout(_NoConnection(), None)  # type: ignore[arg-type]
    reapply_migration_lock_timeout(None)(ctx=_NoConnection(), step=None, heads=set(), run_args={})


def _calls(tree: ast.Module, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    ]


def test_env_py_installs_the_lock_timeout_on_the_online_connection() -> None:
    tree = ast.parse(ENV_PY.read_text(encoding="utf-8"))

    assert _calls(tree, "migration_lock_timeout")
    assert _calls(tree, "install_migration_lock_timeout")
    (online,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "do_run_migrations"
    ]
    configure = [
        node
        for node in ast.walk(online)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "configure"
    ]
    assert configure, "do_run_migrations no longer calls context.configure"
    callbacks = [
        kw.value for call in configure for kw in call.keywords if kw.arg == "on_version_apply"
    ]
    assert len(callbacks) == 1
    assert isinstance(callbacks[0], ast.Call)
    assert isinstance(callbacks[0].func, ast.Name)
    assert callbacks[0].func.id == "reapply_migration_lock_timeout"


# --- validate_constraint / session_lock_timeout / index_is_invalid (#2240) ---


class _Rows:
    def __init__(self, row: object) -> None:
        self._row = row

    def first(self) -> object:
        return self._row


class _ProbeBind:
    """Records the probe's statement and parameters; answers with ``row``."""

    def __init__(self, row: object) -> None:
        self.row = row
        self.calls: list[tuple[str, dict]] = []

    def execute(self, statement, params=None, **_kwargs) -> _Rows:
        self.calls.append((str(statement), dict(params or {})))
        return _Rows(self.row)


def _offline(fn, bind: object | None = None) -> list[str]:
    return offline_sql(fn, None if bind is None else (lambda _buf: bind))


@pytest.mark.parametrize("env", ["5s", "30s", "0", None])
def test_validate_constraint_runs_in_a_transaction_of_its_own(monkeypatch, env) -> None:
    """Commit, VALIDATE, commit: the cap is the transaction's own ``SET LOCAL``
    (env.py), so the helper sets no session state whatever the override."""
    if env is None:
        monkeypatch.delenv(MIGRATION_LOCK_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(MIGRATION_LOCK_TIMEOUT_ENV, env)

    lines = _offline(lambda: validate_constraint("memories", "ck_memories_x"))

    assert lines == [
        "COMMIT;",
        "BEGIN;",
        "ALTER TABLE memories VALIDATE CONSTRAINT ck_memories_x;",
        "COMMIT;",
        "BEGIN;",
    ]


@pytest.mark.parametrize(
    ("table", "name"),
    [
        ("memories; DROP TABLE api_keys", "ck"),
        ("memories", "ck x"),
        ("Memories", "ck"),
        ('"memories"', "ck"),
        ("memories", "c" * 64),
        ("", "ck"),
    ],
)
def test_validate_constraint_refuses_a_non_identifier(table: str, name: str) -> None:
    with pytest.raises(ValueError, match="identifier"):
        _offline(lambda: validate_constraint(table, name))


def test_session_lock_timeout_resets_when_the_body_raises() -> None:
    def _body() -> None:
        with session_lock_timeout("750ms"):
            op.execute("UPDATE t SET a = 1")
            raise RuntimeError("batch failed")

    buf: list[str] = []

    def _run() -> None:
        try:
            _body()
        except RuntimeError:
            buf.append("raised")

    lines = _offline(_run)

    assert buf == ["raised"]
    assert lines == ["SET lock_timeout = '750ms';", "UPDATE t SET a = 1;", "RESET lock_timeout;"]


def test_session_lock_timeout_off_sends_nothing() -> None:
    def _run() -> None:
        with session_lock_timeout(None):
            op.execute("UPDATE t SET a = 1")

    assert _offline(_run) == ["UPDATE t SET a = 1;"]


def test_session_lock_timeout_refuses_a_non_duration() -> None:
    def _run() -> None:
        with session_lock_timeout("5s'; SELECT 1; --"):
            pass

    with pytest.raises(ValueError):
        _offline(_run)


@pytest.mark.parametrize(("row", "expected"), [((1,), True), (None, False)])
def test_index_is_invalid_reads_pg_index(row: object, expected: bool) -> None:
    bind = _ProbeBind(row)
    seen: list[bool] = []

    _offline(lambda: seen.append(index_is_invalid("ix_t_a")), bind=bind)

    assert seen == [expected]
    ((statement, params),) = bind.calls
    assert "indisvalid IS FALSE" in statement
    assert "pg_table_is_visible(c.oid)" in statement
    assert "c.relname = :name" in statement
    assert params == {"name": "ix_t_a"}


# --- downgrade_runs / check_downgrade_floors (#3060) ---

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
F72 = "f72_3060_usage_epoch"


class _Env:
    """An EnvironmentContext as a revision's downgrade sees it."""

    def __init__(self, destination: str | None, starting: tuple[str, ...] | None) -> None:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        self.config = Config(str(ALEMBIC_INI))
        if starting is not None:
            self.config.attributes[migration_helpers.STARTING_HEADS_ATTRIBUTE] = starting
        self.script = ScriptDirectory.from_config(self.config)
        self._destination = destination

    def get_revision_argument(self) -> str | None:
        return self._destination


class _Ctx:
    def __init__(self, env: _Env | None, current: tuple[str, ...]) -> None:
        self.environment_context = env
        self._current = current

    def get_current_heads(self) -> tuple[str, ...]:
        return self._current


def _fake_op(monkeypatch, ctx: _Ctx, bind: object | None = None) -> None:
    class _Op:
        @staticmethod
        def get_context() -> _Ctx:
            return ctx

        @staticmethod
        def get_bind() -> object | None:
            return bind

    monkeypatch.setattr(migration_helpers, "op", _Op)


F73 = "f73_3068_llm_log_user_fact"
F74 = "f74_3068_user_fact_mark"


@pytest.mark.parametrize(
    ("destination", "starting", "current", "expected"),
    [
        # Below f72: by id, by prefix, base, relative.
        ("f71_3020_supersede_apply_switch", (F74,), (F74,), True),
        ("f71_3020", (F74,), (F74,), True),
        (None, (F74,), (F74,), True),
        ("-3", (F74,), (F74,), True),
        # To f72 or above: f72's downgrade does not run.
        (F72, (F74,), (F74,), False),
        ("f72", (F74,), (F74,), False),
        (F73, (F74,), (F74,), False),
        ("-2", (F74,), (F74,), False),
        ("-1", (F73,), (F73,), False),
        # Relative to where the command started, not to the step running now
        # (the stamp of f74's step already reads f73 when f73's runs).
        ("-2", (F74,), (F73,), False),
        ("-3", (F74,), (F73,), True),
        # Without the starting heads: the current ones.
        ("-2", None, (F73,), True),
        # Unresolvable: the safe side.
        ("no-such-revision", (F74,), (F74,), True),
    ],
)
def test_downgrade_runs_resolves_the_command_target(
    monkeypatch, destination, starting, current, expected
) -> None:
    _fake_op(monkeypatch, _Ctx(_Env(destination, starting), current))
    assert migration_helpers.downgrade_runs(F72) is expected


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below f72 (and f70): the epoch first.
        ("f69_3053_usage_rollup", [(1,)], "cannot go below f72_3060_usage_epoch", 1),
        # Epoch 0, then f70's two probes in f70's order.
        ("f69_3053_usage_rollup", [None, (1,)], "page or review feeds", 2),
        ("f69_3053_usage_rollup", [None, None, (1,)], "stores record schema version 2", 3),
        ("f69_3053_usage_rollup", [None, None, None], None, 3),
        # Below f72, above f70: the epoch only.
        ("f71_3020_supersede_apply_switch", [None], None, 1),
        # At f72 or above: nothing is read.
        (F72, [], None, 0),
    ],
)
def test_check_downgrade_floors(monkeypatch, destination, rows, refusal, probes) -> None:
    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (F74,)), (F74,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert len(bind.calls) == probes


F88 = "f88_3245_sleep_job_switches"
F89 = "f89_3245_lane_decisions"
# f89 sits on f90 (the topic bundle tables): a downgrade to f90 goes below f89.
F90 = "f90_3245_topic_bundles"


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below f89: the 'sleep' writer probe first, and it refuses.
        (F88, [(1,)], "cannot go below f89_3245_lane_decisions", 1),
        (F90, [(1,)], "cannot go below f89_3245_lane_decisions", 1),
        # No such revision, below f89 and above f72: nothing else is read.
        (F88, [None], None, 1),
        # Below f72 too: the sleep probe, then the epoch, then f70's two.
        ("f69_3053_usage_rollup", [None, None, None, None], None, 4),
        # At f89: f89's downgrade does not run; nothing is read.
        (F89, [], None, 0),
    ],
)
def test_the_f89_floor(monkeypatch, destination, rows, refusal, probes) -> None:
    """#3245: a revision with writer 'sleep' stops a downgrade below f89
    before any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (F89,)), (F89,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert len(bind.calls) == probes
    if probes:
        assert bind.calls[0][0] == migration_helpers._SLEEP_REVISION_EXISTS


def test_the_f89_floor_is_what_f89_refuses_with() -> None:
    """f89's own downgrade raises the floor's message, read by the floor's probe."""
    source = (Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{F89}.py").read_text(
        encoding="utf-8"
    )
    assert "raise RuntimeError(SLEEP_WRITER_DOWNGRADE_REFUSAL)" in source
    assert "if sleep_revisions_exist():" in source
    assert "writer = 'sleep'" in migration_helpers._SLEEP_REVISION_EXISTS
    assert F89 in migration_helpers.SLEEP_WRITER_DOWNGRADE_REFUSAL


def test_the_f70_floor_matches_f70_itself() -> None:
    """The early f70 check asks what f70's downgrade asks and says what it says."""
    source = (
        Path(__file__).resolve().parents[2] / "alembic" / "versions" / "f70_3055_sync_schema_v2.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    # Adjacent string literals parse as one constant.
    literals = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for value in (
        migration_helpers._SYNC_V2_FEED,
        migration_helpers._SYNC_V2_FEED_REFUSAL,
        migration_helpers._SYNC_V2_INSTALLATION,
        migration_helpers._SYNC_V2_INSTALLATION_REFUSAL,
    ):
        assert value in literals, value
    assert "_VERSION_1 = 1" in source


def test_env_py_keeps_the_starting_heads() -> None:
    text = ENV_PY.read_text(encoding="utf-8")
    assert "config.attributes[STARTING_HEADS_ATTRIBUTE] = context.get_context()" in text


def test_every_downgrade_above_f72_checks_the_floors_first() -> None:
    """The module rule: the downgrade of every revision above f72 calls
    ``check_downgrade_floors()`` as its first statement, so a command that
    would reach a refusal further down refuses before any revision above it
    changes anything, whatever commits a later revision adds."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    above = []
    for rev in script.walk_revisions("base", "heads"):
        if rev.revision == F72:
            break
        above.append(rev)
    assert above, "no revision above f72"

    missing = []
    for rev in above:
        assert rev.path is not None
        tree = ast.parse(Path(rev.path).read_text(encoding="utf-8"))
        (downgrade,) = (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "downgrade"
        )
        body = [
            stmt
            for stmt in downgrade.body
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
        ]
        first = body[0] if body else None
        if not (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Call)
            and isinstance(first.value.func, ast.Name)
            and first.value.func.id == "check_downgrade_floors"
        ):
            missing.append(rev.revision)
    assert missing == []
