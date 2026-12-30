"""DB contract for g01 (#3401): the terms acceptance source ``start``.

- upgrade widens ``valid_terms_acceptance_source`` and changes nothing else;
  it can be run again;
- downgrade refuses, before changing anything, while a row has the source,
  also when the target is a lower revision and also when the row was committed
  while the downgrade waited for the table; otherwise it restores the previous
  CHECK;
- an upgrade that runs the revision before it too has committed that one while
  this one waits for the table: nothing is held on ``users``.
"""

from __future__ import annotations

import importlib.util
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from alembic import command
from db.migration_helpers import TERMS_SOURCE_START_REVISION
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)
from tests.integration.test_f70_3055_commit_point_lock_db import _lock_timeout

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / f"{TERMS_SOURCE_START_REVISION}.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_terms_source_start", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
G01_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_REFUSAL = "cannot go below g01_"
_CHECK = "valid_terms_acceptance_source"
OLD = ["login", "join", "password", "reaccept"]
NEW = [*OLD, "start"]


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _source_check(conn: Connection) -> tuple[bool, list[str]]:
    """Whether the CHECK is validated, and the values it names, in order."""
    validated, definition = conn.execute(
        text(
            "SELECT convalidated, pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = 'terms_acceptances'::regclass AND conname = :name"
        ),
        {"name": _CHECK},
    ).one()
    return validated, definition.split("'")[1::2]


def _others(conn: Connection) -> set[tuple[str, str]]:
    """Every other constraint and every index of the table."""
    constraints = conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = 'terms_acceptances'::regclass AND conname <> :name"
        ),
        {"name": _CHECK},
    )
    indexes = conn.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'terms_acceptances'")
    )
    return {tuple(row) for row in [*constraints, *indexes]}


_INSERT = text("INSERT INTO terms_acceptances (user_id, version, source) VALUES (:u, 'v2', :s)")


class _Seed:
    """One account with one acceptance per source of the previous CHECK, committed."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.user_id = f"g01-{uuid4().hex[:8]}"

    def create(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (email, user_id, role, timezone, locale, is_initial_admin)"
                    " VALUES (:e, :u, 'user', 'UTC', 'en', false)"
                ),
                {"u": self.user_id, "e": f"{self.user_id}@example.org"},
            )
        for source in OLD:
            self.accept(source)

    def accept(self, source: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(_INSERT, {"u": self.user_id, "s": source})

    def forget_starts(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM terms_acceptances WHERE source = 'start'"))

    def rows(self) -> list[tuple]:
        with self.engine.begin() as conn:
            found = conn.execute(
                text("SELECT * FROM terms_acceptances WHERE user_id = :u ORDER BY id"),
                {"u": self.user_id},
            )
            return [tuple(row) for row in found]

    def cleanup(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE user_id = :u"), {"u": self.user_id})


@pytest.fixture
def seed() -> Iterator[_Seed]:
    """A schema at the prior revision with the seeded rows; left at head."""
    _reset_alembic_state()
    engine = _sync_engine()
    seeded = _Seed(engine)
    try:
        _upgrade(PRIOR_REV)
        seeded.create()
        yield seeded
    finally:
        try:
            _upgrade("head")
            seeded.cleanup()
        finally:
            engine.dispose()


def _assert_as_upgraded(seed: _Seed) -> None:
    with seed.engine.begin() as conn:
        assert _source_check(conn) == (True, NEW)
        assert _version(conn) == G01_REV


def test_the_revision_id() -> None:
    assert G01_REV == TERMS_SOURCE_START_REVISION
    assert len(G01_REV) <= 32
    assert PRIOR_REV == "g00_3385_host_profile_access"


def test_upgrade_widens_the_check(seed: _Seed) -> None:
    with pytest.raises(IntegrityError, match=_CHECK):
        seed.accept("start")
    with seed.engine.begin() as conn:
        assert _source_check(conn) == (True, OLD)
        others = _others(conn)
    before = seed.rows()

    _upgrade(G01_REV)

    _assert_as_upgraded(seed)
    assert seed.rows() == before
    with seed.engine.begin() as conn:
        assert _others(conn) == others
    seed.accept("start")
    with pytest.raises(IntegrityError, match=_CHECK):
        seed.accept("other")


def test_upgrade_can_be_run_again(seed: _Seed) -> None:
    _upgrade(G01_REV)
    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    _upgrade(G01_REV)
    _assert_as_upgraded(seed)


def test_downgrade_restores_the_check_when_no_row_needs_it(seed: _Seed) -> None:
    _upgrade(G01_REV)
    before = seed.rows()
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _source_check(conn) == (True, OLD)
        assert _version(conn) == PRIOR_REV
    assert seed.rows() == before
    with pytest.raises(IntegrityError, match=_CHECK):
        seed.accept("start")


def test_downgrade_refuses_while_a_start_row_exists(seed: _Seed) -> None:
    _upgrade(G01_REV)
    seed.accept("start")
    before = seed.rows()
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade(PRIOR_REV)
    _assert_as_upgraded(seed)
    assert seed.rows() == before
    seed.accept("start")
    seed.forget_starts()
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _source_check(conn) == (True, OLD)


def test_a_lower_target_refuses_the_same_way_first(seed: _Seed) -> None:
    _upgrade(G01_REV)
    seed.accept("start")
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade("f99_3378_workspace_kind")
    _assert_as_upgraded(seed)
    with seed.engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('account_host_profiles')")) is not None


#: The backend that waits for ACCESS EXCLUSIVE on ``:table`` behind ``:holder``.
_WAITS_FOR_A_TABLE = text(
    "SELECT pid FROM pg_locks WHERE NOT granted AND locktype = 'relation'"
    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    " AND relation = CAST(:table AS regclass) AND mode = 'AccessExclusiveLock'"
    " AND :holder = ANY (pg_blocking_pids(pid))"
)


def _waiter(
    watch: Connection, holder: Connection, table: str, worker: threading.Thread
) -> int | None:
    """The backend that waits for ACCESS EXCLUSIVE on ``table`` behind ``holder``."""
    pid = holder.scalar(text("SELECT pg_backend_pid()"))
    deadline = time.monotonic() + 20
    while worker.is_alive() and time.monotonic() < deadline:
        waiter = watch.scalar(_WAITS_FOR_A_TABLE, {"holder": pid, "table": table})
        watch.rollback()
        if waiter is not None:
            return waiter
        time.sleep(0.05)
    return None


def test_the_revision_before_is_committed_while_the_upgrade_waits() -> None:
    """An upgrade of both revisions waits for the table without a lock on ``users``."""
    _reset_alembic_state()
    engine = _sync_engine()
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            with _lock_timeout("30s"):
                _upgrade(G01_REV)
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    try:
        _upgrade("f99_3378_workspace_kind")
        with engine.connect() as first, engine.connect() as request, engine.connect() as watch:
            for conn in (first, request):
                # Ends the holder if the test stops early: no lock outlives it.
                conn.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
                conn.commit()
            # Stops the revision before this one behind its first commit point: it
            # is done with ``terms_acceptances`` and has not created its table yet.
            first.scalar(text("SELECT count(*) FROM email_signup_requests"))
            worker.start()
            try:
                assert _waiter(watch, first, "email_signup_requests", worker), errors
                request.scalar(text("SELECT count(*) FROM terms_acceptances"))
                first.rollback()
                waiter = _waiter(watch, request, "terms_acceptances", worker)
                assert waiter, errors
                assert _version(watch) == PRIOR_REV
                held = watch.scalars(
                    text(
                        "SELECT mode FROM pg_locks WHERE granted AND pid = :pid"
                        " AND relation = 'users'::regclass"
                    ),
                    {"pid": waiter},
                ).all()
                assert held == []
            finally:
                first.rollback()
                request.rollback()
                worker.join(40)
        assert not worker.is_alive()
        assert errors == []
        with engine.begin() as conn:
            assert _version(conn) == G01_REV
            assert _source_check(conn) == (True, NEW)
    finally:
        try:
            _upgrade("head")
        finally:
            engine.dispose()


def test_a_row_committed_while_the_downgrade_waits_is_seen_under_the_lock(seed: _Seed) -> None:
    """The first probe cannot see the uncommitted row; the one under the lock does."""
    _upgrade(G01_REV)
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            with _lock_timeout("30s"):
                _downgrade(PRIOR_REV)
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    with seed.engine.connect() as request, seed.engine.connect() as watch:
        # Ends the request if the test stops early: no lock outlives it.
        request.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
        request.commit()
        request.execute(_INSERT, {"u": seed.user_id, "s": "start"})
        worker.start()
        try:
            assert _waiter(watch, request, "terms_acceptances", worker), errors
            request.commit()
        finally:
            request.rollback()
            worker.join(40)
    assert not worker.is_alive()
    (error,) = errors
    assert isinstance(error, RuntimeError)
    assert _REFUSAL in str(error)
    _assert_as_upgraded(seed)
    assert len(seed.rows()) == len(OLD) + 1
