"""Unit tests for the migration helpers (#2300, #2240). No database."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, call

import pytest
import sqlalchemy as sa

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
    def __init__(self, env: _Env | None, current: tuple[str, ...], *, as_sql: bool = False) -> None:
        self.environment_context = env
        self.as_sql = as_sql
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


F98 = "f98_3346_memory_source"
F99 = migration_helpers.WORKSPACE_KIND_REVISION
F99_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{F99}.py"


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below f99: is the column there, and does a row have a value.
        (F98, [(1,), (1,)], "cannot go below f99_", 2),
        (F98, [(1,), None], None, 2),
        # f99's own downgrade dropped the column already: the rows are not read.
        (F98, [None], None, 1),
        # Below f89 too: the column, the rows, f97's two, then f89's probe.
        (F88, [(1,), None, (1,), None, None], None, 5),
        # At f99: its downgrade does not run; nothing is read.
        (F99, [], None, 0),
    ],
)
def test_the_workspace_kind_floor(monkeypatch, destination, rows, refusal, probes) -> None:
    """#3378: a workspace of a host profile stops a downgrade below f99
    before any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (F99,)), (F99,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert len(bind.calls) == probes
    if probes:
        assert bind.calls[0][0] == migration_helpers._HOST_PROFILE_COLUMN_EXISTS
    if probes > 1:
        assert bind.calls[1][0] == migration_helpers._PROFILE_WORKSPACE_EXISTS


def test_the_workspace_kind_floor_is_what_the_revision_refuses_with() -> None:
    source = F99_PATH.read_text(encoding="utf-8")
    assert "raise RuntimeError(WORKSPACE_KIND_DOWNGRADE_REFUSAL)" in source
    assert "if profile_workspaces_exist():" in source
    assert f'revision: str = "{F99}"' in source
    assert len(F99) <= 32
    assert F99 in migration_helpers.WORKSPACE_KIND_DOWNGRADE_REFUSAL
    assert "host_profile_id IS NOT NULL" in migration_helpers._PROFILE_WORKSPACE_EXISTS


@pytest.mark.parametrize("found_under_the_lock", [False, True])
def test_the_revision_downgrades_in_one_transaction(monkeypatch, found_under_the_lock) -> None:
    """The second probe runs under the ALTER's lock, before anything is dropped."""
    spec = importlib.util.spec_from_file_location("_workspace_kind_migration", F99_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    steps = MagicMock()
    steps.profile_workspaces_exist.return_value = found_under_the_lock
    for name in ("op", "check_downgrade_floors", "profile_workspaces_exist"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    up_to_the_probe = [
        call.check_downgrade_floors(),
        call.op.execute(
            "ALTER TABLE workspaces DROP CONSTRAINT IF EXISTS valid_workspace_host_profile_id"
        ),
        call.profile_workspaces_exist(),
    ]
    if found_under_the_lock:
        with pytest.raises(RuntimeError, match="cannot go below f99_"):
            module.downgrade()
        assert steps.mock_calls == up_to_the_probe
        return
    module.downgrade()
    # No ``op.get_context()``: no autocommit block, so nothing commits early.
    assert steps.mock_calls == [
        *up_to_the_probe,
        call.op.drop_index(
            "ux_workspaces_owner_host_profile", table_name="workspaces", if_exists=True
        ),
        call.op.drop_column("workspaces", "host_profile_id", if_exists=True),
    ]


F96 = "f96_3344_measurements_time_idx"
F97 = migration_helpers.MEASUREMENT_MEMORY_REVISION


@pytest.mark.parametrize(
    ("start", "destination", "rows", "refusal", "probes"),
    [
        # Below f97: is the column there, and does a row have a value.
        (F97, F96, [(1,), (1,)], "cannot go below f97_", 2),
        (F97, F96, [(1,), None], None, 2),
        # f97's own downgrade dropped the column already: the rows are not read.
        (F97, F96, [None], None, 1),
        # Below f89 too: f97's two probes, then f89's.
        (F97, F88, [(1,), (1,)], "cannot go below f97_", 2),
        (F97, F88, [(1,), None, (1,)], "cannot go below f89_", 3),
        # From f98 it refuses while f98's downgrade has changed nothing.
        (F98, F96, [(1,), (1,)], "cannot go below f97_", 2),
        # At f97: its downgrade does not run; nothing is read.
        (F98, F97, [], None, 0),
    ],
)
def test_the_measurement_memory_floor(
    monkeypatch, start, destination, rows, refusal, probes
) -> None:
    """#3386: an observation attached to a memory stops a downgrade below f97
    before any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (start,)), (start,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    expected = [
        migration_helpers._MEASUREMENT_MEMORY_COLUMN_EXISTS,
        migration_helpers._ATTACHED_OBSERVATION_EXISTS,
        migration_helpers._SLEEP_REVISION_EXISTS,
    ]
    assert [statement for statement, _ in bind.calls] == expected[:probes]


def test_the_measurement_memory_floor_says_what_to_decide() -> None:
    source = (Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{F97}.py").read_text(
        encoding="utf-8"
    )
    assert f'revision: str = "{F97}"' in source
    assert "memory_id IS NOT NULL" in migration_helpers._ATTACHED_OBSERVATION_EXISTS
    refusal = migration_helpers.MEASUREMENT_MEMORY_DOWNGRADE_REFUSAL
    assert f"cannot go below {F97}" in refusal
    assert "delete those observations" in refusal
    assert "UPDATE measurements SET memory_id = NULL WHERE memory_id IS NOT NULL" in refusal
    assert "stops before changing anything" in refusal
    assert "the API and the workers stopped" in refusal


@pytest.mark.parametrize("found_under_the_lock", [False, True])
def test_the_measurement_memory_revision_downgrades_in_one_transaction(
    monkeypatch, found_under_the_lock
) -> None:
    """It commits what the revisions above did, then nothing of its own. The
    second probe runs under the ALTER's lock, before anything is dropped."""
    path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{F97}.py"
    spec = importlib.util.spec_from_file_location("_measurement_memory_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    steps = MagicMock()
    steps.attached_observations_exist.return_value = found_under_the_lock
    for name in ("op", "commit_point", "check_downgrade_floors", "attached_observations_exist"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    up_to_the_probe = [
        call.commit_point(),
        call.check_downgrade_floors(),
        call.op.execute(
            "ALTER TABLE measurements DROP CONSTRAINT IF EXISTS fk_measurements_memory"
        ),
        call.attached_observations_exist(),
    ]
    if found_under_the_lock:
        with pytest.raises(RuntimeError, match="cannot go below f97_"):
            module.downgrade()
        assert steps.mock_calls == up_to_the_probe
        return
    module.downgrade()
    assert steps.mock_calls == [
        *up_to_the_probe,
        call.op.drop_column("measurements", "memory_id", if_exists=True),
        call.op.drop_table("memory_write_receipts", if_exists=True),
    ]


G00 = migration_helpers.HOST_PROFILE_ACCESS_REVISION
G00_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{G00}.py"


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below g00: is the table there, and does a row need what g00 added.
        (F99, [(1,), (1,)], "cannot go below g00_", 2),
        (F99, [(1,), None], None, 2),
        # g00's own downgrade dropped the table already: the rows are not read.
        (F99, [None], None, 1),
        # Below f99 too: g00's two probes, then f99's two.
        (F98, [(1,), None, (1,), None], None, 4),
        # Below f97 too: g00's, f99's, then f97's.
        (F96, [(1,), None, (1,), None, (1,), (1,)], "cannot go below f97_", 6),
        # At g00: its downgrade does not run; nothing is read.
        (G00, [], None, 0),
    ],
)
def test_the_host_profile_access_floor(monkeypatch, destination, rows, refusal, probes) -> None:
    """#3385: a row that needs g00's table or column stops a downgrade below
    g00 before any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (G00,)), (G00,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert len(bind.calls) == probes
    if probes:
        assert bind.calls[0][0] == migration_helpers._ACCOUNT_HOST_PROFILES_EXISTS
    if probes > 1:
        assert bind.calls[1][0] == migration_helpers._HOST_PROFILE_ACCESS_ROW_EXISTS


def test_the_host_profile_access_floor_is_what_the_revision_refuses_with() -> None:
    source = G00_PATH.read_text(encoding="utf-8")
    assert "raise RuntimeError(HOST_PROFILE_ACCESS_DOWNGRADE_REFUSAL)" in source
    assert "if host_profile_access_rows_exist():" in source
    assert f'revision: str = "{G00}"' in source
    assert len(G00) <= 32
    assert G00 in migration_helpers.HOST_PROFILE_ACCESS_DOWNGRADE_REFUSAL
    probe = migration_helpers._HOST_PROFILE_ACCESS_ROW_EXISTS
    assert "account_host_profiles" in probe
    assert "host_profile IS NOT NULL" in probe


@pytest.mark.parametrize("found_under_the_lock", [False, True])
def test_the_access_revision_downgrades_in_one_transaction(
    monkeypatch, found_under_the_lock
) -> None:
    """The second probe runs under the table locks, before anything is dropped."""
    spec = importlib.util.spec_from_file_location("_host_profile_access_migration", G00_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    steps = MagicMock()
    steps.host_profile_access_rows_exist.return_value = found_under_the_lock
    for name in ("op", "check_downgrade_floors", "host_profile_access_rows_exist"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    up_to_the_probe = [
        call.check_downgrade_floors(),
        call.op.execute(
            "LOCK TABLE users, account_host_profiles, terms_acceptances, "
            "email_signup_requests IN ACCESS EXCLUSIVE MODE"
        ),
        call.host_profile_access_rows_exist(),
    ]
    if found_under_the_lock:
        with pytest.raises(RuntimeError, match="cannot go below g00_"):
            module.downgrade()
        assert steps.mock_calls == up_to_the_probe
        return
    module.downgrade()
    # No ``op.get_context()``: no autocommit block, so nothing commits early.
    assert steps.mock_calls == [
        *up_to_the_probe,
        call.op.drop_table("account_host_profiles", if_exists=True),
        call.op.drop_column("email_signup_requests", "host_profile", if_exists=True),
        call.op.drop_column("terms_acceptances", "host_profile", if_exists=True),
    ]


G01 = migration_helpers.TERMS_SOURCE_START_REVISION
G01_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{G01}.py"


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below g01: does a row have the source.
        (G00, [(1,)], "cannot go below g01_", 1),
        (G00, [None], None, 1),
        # Below g00 too: g01's probe, then g00's two.
        (F99, [(1,)], "cannot go below g01_", 1),
        (F99, [None, (1,), (1,)], "cannot go below g00_", 3),
        (F99, [None, (1,), None], None, 3),
        # At g01: its downgrade does not run; nothing is read.
        (G01, [], None, 0),
    ],
)
def test_the_terms_source_start_floor(monkeypatch, destination, rows, refusal, probes) -> None:
    """#3401: a row the previous CHECK does not accept stops a downgrade below
    g01 before any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (G01,)), (G01,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert [statement for statement, _ in bind.calls] == [
        migration_helpers._TERMS_SOURCE_START_ROW_EXISTS,
        migration_helpers._ACCOUNT_HOST_PROFILES_EXISTS,
        migration_helpers._HOST_PROFILE_ACCESS_ROW_EXISTS,
    ][:probes]


def test_the_terms_source_start_floor_is_what_the_revision_refuses_with() -> None:
    source = G01_PATH.read_text(encoding="utf-8")
    assert "raise RuntimeError(TERMS_SOURCE_START_DOWNGRADE_REFUSAL)" in source
    assert "if terms_source_start_rows_exist():" in source
    assert f'revision: str = "{G01}"' in source
    assert len(G01) <= 32
    assert G01 in migration_helpers.TERMS_SOURCE_START_DOWNGRADE_REFUSAL


def _g01_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_terms_source_start_migration", G01_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_terms_source_revision_upgrades_in_short_locks(monkeypatch) -> None:
    """A commit point, one swap that scans nothing, then the scan in a transaction of its own."""
    module = _g01_module()
    steps = MagicMock()
    for name in ("op", "commit_point", "validate_constraint"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    module.upgrade()

    committed, swap, validated = steps.mock_calls
    assert committed == call.commit_point()
    assert swap[0] == "op.execute"
    assert str(swap.args[0]) == (
        "ALTER TABLE terms_acceptances "
        "DROP CONSTRAINT IF EXISTS valid_terms_acceptance_source, "
        "ADD CONSTRAINT valid_terms_acceptance_source "
        "CHECK (source IN ('login', 'join', 'password', 'reaccept', 'start')) NOT VALID"
    )
    assert validated == call.validate_constraint(
        "terms_acceptances", "valid_terms_acceptance_source"
    )


@pytest.mark.parametrize("found_under_the_lock", [False, True])
def test_the_terms_source_revision_downgrades_under_the_table_lock(
    monkeypatch, found_under_the_lock
) -> None:
    """The second probe runs under the table lock, before the CHECK is swapped."""
    module = _g01_module()
    steps = MagicMock()
    steps.terms_source_start_rows_exist.return_value = found_under_the_lock
    for name in (
        "op",
        "check_downgrade_floors",
        "terms_source_start_rows_exist",
        "validate_constraint",
    ):
        monkeypatch.setattr(module, name, getattr(steps, name))

    up_to_the_probe = [
        call.check_downgrade_floors(),
        call.op.execute("LOCK TABLE terms_acceptances IN ACCESS EXCLUSIVE MODE"),
        call.terms_source_start_rows_exist(),
    ]
    if found_under_the_lock:
        with pytest.raises(RuntimeError, match="cannot go below g01_"):
            module.downgrade()
        assert steps.mock_calls == up_to_the_probe
        return
    module.downgrade()
    assert steps.mock_calls[:3] == up_to_the_probe
    swap, validated = steps.mock_calls[3:]
    assert swap[0] == "op.execute"
    assert str(swap.args[0]) == (
        "ALTER TABLE terms_acceptances "
        "DROP CONSTRAINT IF EXISTS valid_terms_acceptance_source, "
        "ADD CONSTRAINT valid_terms_acceptance_source "
        "CHECK (source IN ('login', 'join', 'password', 'reaccept')) NOT VALID"
    )
    assert validated == call.validate_constraint(
        "terms_acceptances", "valid_terms_acceptance_source"
    )


G05 = migration_helpers.RECEIPT_CALLER_SCOPE_REVISION
G05_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{G05}.py"
G04 = "g04_3410_oauth_grant_id_index"


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below g05: is the column there, and does a receipt have a scope.
        (G04, [(1,), (1,)], "cannot go below g05_", 2),
        (G04, [(1,), None], None, 2),
        # g05's own downgrade dropped the column already: the rows are not read.
        (G04, [None], None, 1),
        # Below g03 too: g05's two probes, then g03's two.
        ("g02_3393_reranker_key_notice", [(1,), (1,)], "cannot go below g05_", 2),
        ("g02_3393_reranker_key_notice", [(1,), None, (1,), (1,)], "cannot go below g03_", 4),
        # At g05: its downgrade does not run; nothing is read.
        (G05, [], None, 0),
    ],
)
def test_the_receipt_caller_scope_floor(monkeypatch, destination, rows, refusal, probes) -> None:
    """#3416: a receipt with a caller scope stops a downgrade below g05 before
    any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (G05,)), (G05,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert [statement for statement, _ in bind.calls] == [
        migration_helpers._RECEIPT_CALLER_SCOPE_COLUMN_EXISTS,
        migration_helpers._SCOPED_WRITE_RECEIPT_EXISTS,
        migration_helpers._OAUTH_HOST_PROFILE_COLUMN_EXISTS,
        migration_helpers._OAUTH_HOST_PROFILE_ROW_EXISTS,
    ][:probes]


def test_the_receipt_caller_scope_floor_is_what_the_revision_refuses_with() -> None:
    source = G05_PATH.read_text(encoding="utf-8")
    assert "raise RuntimeError(RECEIPT_CALLER_SCOPE_DOWNGRADE_REFUSAL)" in source
    assert "if scoped_write_receipts_exist():" in source
    assert f'revision: str = "{G05}"' in source
    assert len(G05) <= 32
    refusal = migration_helpers.RECEIPT_CALLER_SCOPE_DOWNGRADE_REFUSAL
    assert G05 in refusal
    # The way out is written down, with what it costs.
    assert "DELETE FROM memory_write_receipts WHERE caller_scope <> ''" in refusal
    assert "stores a second memory" in refusal
    assert "stops before changing anything" in refusal


@pytest.mark.parametrize("found_under_the_lock", [False, True])
def test_the_receipt_caller_scope_revision_downgrades_in_one_transaction(
    monkeypatch, found_under_the_lock
) -> None:
    """The second probe runs under the table lock, before the key is replaced."""
    spec = importlib.util.spec_from_file_location("_receipt_caller_scope_migration", G05_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    steps = MagicMock()
    steps.scoped_write_receipts_exist.return_value = found_under_the_lock
    for name in ("op", "check_downgrade_floors", "scoped_write_receipts_exist", "commit_point"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    up_to_the_probe = [
        call.check_downgrade_floors(),
        call.op.execute("LOCK TABLE memory_write_receipts IN ACCESS EXCLUSIVE MODE"),
        call.scoped_write_receipts_exist(),
    ]
    if found_under_the_lock:
        with pytest.raises(RuntimeError, match="cannot go below g05_"):
            module.downgrade()
        assert steps.mock_calls == up_to_the_probe
        return
    module.downgrade()
    # No ``op.get_context()`` and no commit point: nothing commits early.
    assert steps.mock_calls == [
        *up_to_the_probe,
        call.op.execute(
            "ALTER TABLE memory_write_receipts "
            "DROP CONSTRAINT IF EXISTS memory_write_receipts_pkey, "
            "ADD CONSTRAINT memory_write_receipts_pkey "
            "PRIMARY KEY (context_id, user_id, idempotency_key)"
        ),
        call.op.drop_column("memory_write_receipts", "caller_scope", if_exists=True),
    ]


G03 = migration_helpers.OAUTH_HOST_PROFILE_REVISION
G03_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{G03}.py"


@pytest.mark.parametrize(
    ("destination", "rows", "refusal", "probes"),
    [
        # Below g03: is the column there, and does a row have a value.
        ("g02_3393_reranker_key_notice", [(1,), (1,)], "cannot go below g03_", 2),
        (G01, [(1,), (1,)], "cannot go below g03_", 2),
        (G01, [(1,), None], None, 2),
        # g03's own downgrade dropped the columns already: the rows are not read.
        (G01, [None], None, 1),
        # Below g01 too: g03's two probes, then g01's one.
        (G00, [(1,), None, None], None, 3),
        (G00, [(1,), None, (1,)], "cannot go below g01_", 3),
        # Below g00 too: g03's, g01's, then g00's two.
        (F99, [(1,), None, None, (1,), None], None, 5),
        # At g03: its downgrade does not run; nothing is read.
        (G03, [], None, 0),
    ],
)
def test_the_oauth_host_profile_floor(monkeypatch, destination, rows, refusal, probes) -> None:
    """#3405: a client, code or token of a host profile stops a downgrade below
    g03 before any revision above it changes anything."""

    class _Bind(_ProbeBind):
        def execute(self, statement, params=None, **_kwargs) -> _Rows:
            self.calls.append((str(statement), dict(params or {})))
            return _Rows(rows[len(self.calls) - 1])

    bind = _Bind(None)
    _fake_op(monkeypatch, _Ctx(_Env(destination, (G03,)), (G03,)), bind)
    if refusal is not None:
        with pytest.raises(RuntimeError, match=refusal):
            migration_helpers.check_downgrade_floors()
    else:
        migration_helpers.check_downgrade_floors()
    assert [statement for statement, _ in bind.calls] == [
        migration_helpers._OAUTH_HOST_PROFILE_COLUMN_EXISTS,
        migration_helpers._OAUTH_HOST_PROFILE_ROW_EXISTS,
        migration_helpers._TERMS_SOURCE_START_ROW_EXISTS,
        migration_helpers._ACCOUNT_HOST_PROFILES_EXISTS,
        migration_helpers._HOST_PROFILE_ACCESS_ROW_EXISTS,
    ][:probes]


def test_the_oauth_host_profile_floor_is_what_the_revision_refuses_with() -> None:
    source = G03_PATH.read_text(encoding="utf-8")
    assert "raise RuntimeError(OAUTH_HOST_PROFILE_DOWNGRADE_REFUSAL)" in source
    assert "if oauth_host_profile_rows_exist():" in source
    assert 'revision: str = "g03_3405_oauth_host_profile"' in source
    assert G03 == "g03_3405_oauth_host_profile"
    assert len(G03) <= 32
    assert G03 in migration_helpers.OAUTH_HOST_PROFILE_DOWNGRADE_REFUSAL
    assert migration_helpers.DOWNGRADE_FLOOR_REVISIONS[:3] == (G05, G03, G01)
    probe = migration_helpers._OAUTH_HOST_PROFILE_ROW_EXISTS
    for table in _g03_module()._TABLES:
        assert f"FROM {table} WHERE host_profile_id IS NOT NULL" in probe
    # A grant id does not hold the downgrade.
    assert "grant_id" not in probe


def _g03_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_oauth_host_profile_migration", G03_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_oauth_profile_revision_upgrades_one_table_at_a_time(monkeypatch) -> None:
    """A commit point first and after each table: one table is locked at a time."""
    module = _g03_module()
    steps = MagicMock()
    for name in ("op", "commit_point"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    module.upgrade()

    seen: list[tuple] = []
    for name, args, kwargs in steps.mock_calls:
        if name == "commit_point":
            seen.append(("commit",))
            continue
        assert name == "op.add_column"
        table, column = args
        assert kwargs == {"if_not_exists": True}
        assert column.nullable is True
        assert column.server_default is None and column.default is None
        if column.name == "host_profile_id":
            assert isinstance(column.type, sa.String) and column.type.length == 64
        else:
            assert isinstance(column.type, sa.UUID)
        seen.append((table, column.name))
    assert seen == [
        ("commit",),
        ("oauth_clients", "host_profile_id"),
        ("commit",),
        ("oauth_authorization_codes", "host_profile_id"),
        ("oauth_authorization_codes", "grant_id"),
        ("commit",),
        ("oauth_device_codes", "host_profile_id"),
        ("oauth_device_codes", "grant_id"),
        ("commit",),
        ("oauth_tokens", "host_profile_id"),
        ("oauth_tokens", "grant_id"),
        ("commit",),
    ]


def test_the_oauth_profile_revision_upgrades_offline() -> None:
    """The script adds the columns if they are missing and commits after each table."""
    commit = ["COMMIT;", "BEGIN;"]
    profile = "ADD COLUMN IF NOT EXISTS host_profile_id VARCHAR(64);"
    grant = "ADD COLUMN IF NOT EXISTS grant_id UUID;"
    expected = [*commit, f"ALTER TABLE oauth_clients {profile}", *commit]
    for table in ("oauth_authorization_codes", "oauth_device_codes", "oauth_tokens"):
        expected += [f"ALTER TABLE {table} {profile}", f"ALTER TABLE {table} {grant}", *commit]
    assert _offline(_g03_module().upgrade) == expected


@pytest.mark.parametrize("found_under_the_lock", [False, True])
def test_the_oauth_profile_revision_downgrades_in_one_transaction(
    monkeypatch, found_under_the_lock
) -> None:
    """The second probe runs under the table locks, before anything is dropped."""
    module = _g03_module()
    steps = MagicMock()
    steps.oauth_host_profile_rows_exist.return_value = found_under_the_lock
    for name in ("op", "check_downgrade_floors", "oauth_host_profile_rows_exist", "commit_point"):
        monkeypatch.setattr(module, name, getattr(steps, name))

    up_to_the_probe = [
        call.check_downgrade_floors(),
        call.op.execute(
            "LOCK TABLE oauth_clients, oauth_authorization_codes, oauth_device_codes, "
            "oauth_tokens IN ACCESS EXCLUSIVE MODE"
        ),
        call.oauth_host_profile_rows_exist(),
    ]
    if found_under_the_lock:
        with pytest.raises(RuntimeError, match="cannot go below g03_"):
            module.downgrade()
        assert steps.mock_calls == up_to_the_probe
        return
    module.downgrade()
    # No ``op.get_context()`` and no commit point: nothing commits early.
    assert steps.mock_calls == [
        *up_to_the_probe,
        call.op.drop_column("oauth_tokens", "grant_id", if_exists=True),
        call.op.drop_column("oauth_tokens", "host_profile_id", if_exists=True),
        call.op.drop_column("oauth_device_codes", "grant_id", if_exists=True),
        call.op.drop_column("oauth_device_codes", "host_profile_id", if_exists=True),
        call.op.drop_column("oauth_authorization_codes", "grant_id", if_exists=True),
        call.op.drop_column("oauth_authorization_codes", "host_profile_id", if_exists=True),
        call.op.drop_column("oauth_clients", "host_profile_id", if_exists=True),
    ]


@pytest.mark.parametrize("revision", migration_helpers.DOWNGRADE_FLOOR_REVISIONS)
def test_a_downgrade_below_a_floor_does_not_run_offline(monkeypatch, revision) -> None:
    """There is no database to ask, and the script would skip the refusal."""
    env = _Env("-1", (revision,))
    _fake_op(monkeypatch, _Ctx(env, (revision,), as_sql=True))
    with pytest.raises(RuntimeError, match=rf"downgrade of {revision} .* offline \(--sql\)"):
        migration_helpers.check_downgrade_floors()


def test_a_downgrade_that_crosses_no_floor_runs_offline(monkeypatch) -> None:
    _fake_op(monkeypatch, _Ctx(_Env(F97, (F98,)), (F98,), as_sql=True))
    migration_helpers.check_downgrade_floors()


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


#: Revisions whose downgrade starts with ``commit_point()``: it commits only the
#: finished downgrades of the revisions above, each of which checked before.
COMMITS_THE_REVISIONS_ABOVE_FIRST = {F97}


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
        expected = ["check_downgrade_floors()"]
        if rev.revision in COMMITS_THE_REVISIONS_ABOVE_FIRST:
            expected.insert(0, "commit_point()")
        if [ast.unparse(stmt) for stmt in body[: len(expected)]] != expected:
            missing.append(rev.revision)
    assert missing == []
