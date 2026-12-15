"""DB contract for f84 (#3166): the append-only triggers, one table per transaction.

- upgrade installs the five triggers and three functions (the history's delete
  rule a DEFERRABLE INITIALLY DEFERRED constraint trigger); downgrade drops
  them; the round trip is repeatable;
- while the upgrade waits for its lock on ``workspace_operation_history``, the
  ``audit_logs`` step is committed and holds nothing (another transaction
  writes ``audit_logs``);
- a lock timeout on the history leaves ``audit_logs`` done and the version at
  the revision before; running the upgrade again finishes it. A downgrade
  stopped after its first step finishes the same way;
- neither the upgrade nor its rerun over installed triggers waits for a
  reader of the two tables (no ``DROP TRIGGER``, so no ACCESS EXCLUSIVE).

The revision before f84 is read from the migration module itself. Not executed
in the local unit run: needs the DB container.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from alembic import command
from db.migration_helpers import MIGRATION_LOCK_TIMEOUT_ENV
from tests.audit_triggers import MIGRATION
from tests.audit_triggers import present as present_triggers
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_and_upgrade_to,
    _sync_engine,
)

F84_REV = MIGRATION.revision
PRIOR_REV = MIGRATION.down_revision
AUDIT_TRIGGERS = {pair for pair in MIGRATION.TRIGGERS if pair[0] == "audit_logs"}
HISTORY_TRIGGERS = set(MIGRATION.TRIGGERS) - AUDIT_TRIGGERS

_WAITING_ON = (
    "SELECT count(*) FROM pg_locks WHERE NOT granted AND locktype = 'relation' "
    "AND relation = CAST(:table AS regclass) AND mode = 'ShareRowExclusiveLock'"
)
_FUNCTIONS = "SELECT proname FROM pg_proc WHERE proname = ANY(:names)"


@contextmanager
def _lock_timeout(value: str) -> Iterator[None]:
    prev = os.environ.get(MIGRATION_LOCK_TIMEOUT_ENV)
    os.environ[MIGRATION_LOCK_TIMEOUT_ENV] = value
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(MIGRATION_LOCK_TIMEOUT_ENV, None)
        else:
            os.environ[MIGRATION_LOCK_TIMEOUT_ENV] = prev


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _functions(conn: Connection) -> set[str]:
    return set(conn.execute(text(_FUNCTIONS), {"names": list(MIGRATION.FUNCTIONS)}).scalars())


def _state(engine) -> tuple[str, set[tuple[str, str]], set[str]]:
    with engine.connect() as conn:
        return _version(conn), present_triggers(conn), _functions(conn)


def _wait_for(predicate: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def _writable(engine, table: str) -> bool:
    """Whether another transaction takes ROW EXCLUSIVE (a writer's lock) within 1 s."""
    with engine.connect() as probe:
        try:
            probe.execute(text("SET LOCAL lock_timeout = '1s'"))
            probe.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))
            return True
        except DBAPIError:
            return False
        finally:
            probe.rollback()


@contextmanager
def _history_written_by_another_transaction(engine) -> Iterator[None]:
    """A transaction that holds a writer's lock on the history until the block ends."""
    with engine.connect() as blocker:
        blocker.execute(text("SET idle_in_transaction_session_timeout = '60s'"))
        blocker.execute(text("LOCK TABLE workspace_operation_history IN ROW EXCLUSIVE MODE"))
        try:
            yield
        finally:
            blocker.rollback()


@contextmanager
def _read_by_another_transaction(engine, *tables: str) -> Iterator[None]:
    """A transaction that holds a reader's lock (ACCESS SHARE: a ``pg_dump``, a
    long export) on each table until the block ends."""
    with engine.connect() as reader:
        reader.execute(text("SET idle_in_transaction_session_timeout = '60s'"))
        for table in tables:
            reader.execute(text(f"LOCK TABLE {table} IN ACCESS SHARE MODE"))
        try:
            yield
        finally:
            reader.rollback()


def _trigger_oids(engine) -> dict[str, int]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT tgname, oid FROM pg_trigger WHERE tgname = ANY(:names)"),
            {"names": [name for _, name in MIGRATION.TRIGGERS]},
        ).tuples()
        return {name: int(oid) for name, oid in rows}


@pytest.fixture
def engine():
    eng = _sync_engine()
    try:
        _reset_and_upgrade_to(PRIOR_REV)
        yield eng
    finally:
        try:
            _upgrade("head")
        finally:
            eng.dispose()


def test_revision_ids() -> None:
    assert F84_REV == "f84_3166_audit_append_only"
    assert len(F84_REV) <= 32
    assert PRIOR_REV == "f85_3165_mae_context_idx"


def test_upgrade_installs_downgrade_drops_and_the_round_trip_repeats(engine) -> None:
    assert _state(engine) == (PRIOR_REV, set(), set())

    _upgrade(F84_REV)
    assert _state(engine) == (F84_REV, set(MIGRATION.TRIGGERS), set(MIGRATION.FUNCTIONS))
    with engine.connect() as conn:
        flags = conn.execute(
            text(
                "SELECT tgname, tgdeferrable, tginitdeferred, tgconstraint <> 0 FROM pg_trigger "
                "WHERE tgname = ANY(:names) ORDER BY tgname"
            ),
            {"names": [name for _, name in MIGRATION.TRIGGERS]},
        ).all()
    assert [tuple(row) for row in flags] == [
        ("audit_logs_no_mutate", False, False, False),
        ("audit_logs_no_truncate", False, False, False),
        ("workspace_operation_history_no_truncate", False, False, False),
        ("workspace_operation_history_no_update", False, False, False),
        ("workspace_operation_history_recent_delete", True, True, True),
    ]

    _downgrade(PRIOR_REV)
    assert _state(engine) == (PRIOR_REV, set(), set())

    _upgrade(F84_REV)
    assert _state(engine) == (F84_REV, set(MIGRATION.TRIGGERS), set(MIGRATION.FUNCTIONS))


def test_audit_logs_is_committed_while_the_history_waits(engine) -> None:
    errors: list[Exception] = []

    def _work() -> None:
        # An Exception is reported by the main thread; anything else ends the
        # thread through threading.excepthook (pytest reports it) and leaves
        # the revision unapplied, which the final _state check catches.
        try:
            with _alembic_at_test_db(), _lock_timeout("20s"):
                command.upgrade(_get_alembic_config(), F84_REV)
        except Exception as exc:
            errors.append(exc)

    with _history_written_by_another_transaction(engine):
        worker = threading.Thread(target=_work, daemon=True)
        worker.start()
        with engine.connect() as watch:

            def _waiting() -> bool:
                watch.rollback()
                found = watch.execute(text(_WAITING_ON), {"table": "workspace_operation_history"})
                return found.scalar_one() == 1

            assert _wait_for(_waiting, 15), errors
            watch.rollback()
            assert present_triggers(watch) == AUDIT_TRIGGERS
            assert _version(watch) == PRIOR_REV
            watch.rollback()
        # audit_logs writers are not held behind the history's lock wait
        assert _writable(engine, "audit_logs")
    worker.join(30)

    assert not worker.is_alive()
    assert errors == []
    assert _state(engine) == (F84_REV, set(MIGRATION.TRIGGERS), set(MIGRATION.FUNCTIONS))


def test_a_lock_timeout_between_the_steps_is_finished_by_a_rerun(engine) -> None:
    with _history_written_by_another_transaction(engine):
        with _alembic_at_test_db(), _lock_timeout("1s"), pytest.raises(DBAPIError) as error:
            command.upgrade(_get_alembic_config(), F84_REV)
        assert "lock timeout" in str(error.value)
    version, triggers, functions = _state(engine)
    assert (version, triggers) == (PRIOR_REV, AUDIT_TRIGGERS)
    assert "audit_logs_append_only" in functions

    _upgrade(F84_REV)
    assert _state(engine) == (F84_REV, set(MIGRATION.TRIGGERS), set(MIGRATION.FUNCTIONS))


def test_a_reader_holds_up_neither_the_upgrade_nor_its_rerun(engine) -> None:
    """The rerun after a lock timeout finds the triggers of the committed step
    in place. Dropping one would take ACCESS EXCLUSIVE and queue behind every
    reader; the upgrade replaces the plain triggers in place and skips the
    constraint trigger, so both runs pass while a reader holds the tables."""
    tables = ("audit_logs", "workspace_operation_history")
    with _read_by_another_transaction(engine, *tables):
        with _alembic_at_test_db(), _lock_timeout("1s"):
            command.upgrade(_get_alembic_config(), F84_REV)
    assert _state(engine) == (F84_REV, set(MIGRATION.TRIGGERS), set(MIGRATION.FUNCTIONS))
    installed = _trigger_oids(engine)

    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    with _read_by_another_transaction(engine, *tables):
        with _alembic_at_test_db(), _lock_timeout("1s"):
            command.upgrade(_get_alembic_config(), F84_REV)
    assert _state(engine) == (F84_REV, set(MIGRATION.TRIGGERS), set(MIGRATION.FUNCTIONS))
    assert _trigger_oids(engine) == installed, "replaced in place, none dropped"


def test_a_downgrade_stopped_after_its_first_step_is_finished_by_a_rerun(engine) -> None:
    _upgrade(F84_REV)
    # the history step's drops committed, the audit_logs step did not run
    with engine.begin() as conn:
        for statement in MIGRATION.HISTORY_DROP:
            conn.execute(text(statement))
    version, triggers, _ = _state(engine)
    assert (version, triggers) == (F84_REV, AUDIT_TRIGGERS)

    _downgrade(PRIOR_REV)
    assert _state(engine) == (PRIOR_REV, set(), set())
    assert HISTORY_TRIGGERS  # the five split into two non-empty steps
