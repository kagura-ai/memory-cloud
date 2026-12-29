"""DB contract for g00 (#3385): the host profiles of an account.

- upgrade adds ``account_host_profiles`` and ``host_profile`` on
  ``terms_acceptances`` and ``email_signup_requests`` (existing rows stay
  NULL, their indexes and CHECKs stay); it can be run again;
- downgrade refuses, before changing anything, while the table has a row or a
  terms acceptance has a ``host_profile``, also when the target is a lower
  revision; otherwise it drops the table and the columns. A value of a pending
  sign-up request does not stop it;
- downgrade waits for ``users`` before it locks anything a request that holds a
  ``users`` row reads next, so the two do not deadlock.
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

from alembic import command
from db.migration_helpers import HOST_PROFILE_ACCESS_REVISION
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
    / f"{HOST_PROFILE_ACCESS_REVISION}.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_g00_3385_migration", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
G00_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_REFUSAL = "cannot go below g00_"


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _columns(conn: Connection, table: str) -> dict[str, tuple]:
    rows = conn.execute(
        text(
            "SELECT column_name, data_type, character_maximum_length, is_nullable, column_default"
            " FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = :t"
        ),
        {"t": table},
    )
    return {row[0]: tuple(row[1:]) for row in rows}


def _shape(conn: Connection) -> dict[str, object]:
    """What the revision adds, as the catalog shows it."""
    constraints = conn.execute(
        text(
            "SELECT conname, contype::text, convalidated, confdeltype::text"
            " FROM pg_constraint"
            " WHERE conrelid = to_regclass('account_host_profiles') AND contype <> 'n'"
        )
    )
    indexes = conn.execute(
        text(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE i.indrelid = to_regclass('account_host_profiles')"
        )
    )
    return {
        "table": _columns(conn, "account_host_profiles"),
        "constraints": {row[0]: tuple(row[1:]) for row in constraints},
        "indexes": set(indexes.scalars()),
        "terms": _columns(conn, "terms_acceptances").get("host_profile"),
        "signups": _columns(conn, "email_signup_requests").get("host_profile"),
    }


_PROFILE_COLUMN = ("character varying", 64, "YES", None)
_TIMESTAMP = "timestamp with time zone"
ABSENT = {"table": {}, "constraints": {}, "indexes": set(), "terms": None, "signups": None}
PRESENT = {
    "table": {
        "id": ("uuid", None, "NO", "gen_random_uuid()"),
        "user_id": ("character varying", 255, "NO", None),
        "host_profile": ("character varying", 64, "NO", None),
        "state": ("character varying", 16, "NO", None),
        "started_via": ("character varying", 16, "NO", None),
        "started_at": (_TIMESTAMP, None, "NO", "now()"),
        "ended_at": (_TIMESTAMP, None, "YES", None),
    },
    "constraints": {
        "account_host_profiles_pkey": ("p", True, " "),
        "uq_account_host_profiles_user_profile": ("u", True, " "),
        "valid_account_host_profile_state": ("c", True, " "),
        "valid_account_host_profile_started_via": ("c", True, " "),
        "valid_account_host_profile_id": ("c", True, " "),
        "fk_account_host_profiles_user": ("f", True, "c"),
    },
    "indexes": {"account_host_profiles_pkey", "uq_account_host_profiles_user_profile"},
    "terms": _PROFILE_COLUMN,
    "signups": _PROFILE_COLUMN,
}

#: Objects of the two existing tables that the revision leaves alone.
_KEPT_INDEXES = {
    "ix_terms_acceptances_user_accepted_at",
    "ix_email_signup_requests_email",
    "ix_email_signup_requests_expires_at",
    "email_signup_requests_token_hash_key",
}
_KEPT_CONSTRAINTS = {"valid_terms_acceptance_source", "email_signup_requests_token_hash_key"}


def _existing_objects(conn: Connection) -> tuple[set[str], set[str]]:
    """All index and constraint names of the two existing tables."""
    tables = "('terms_acceptances'::regclass, 'email_signup_requests'::regclass)"
    indexes = conn.execute(
        text(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            f" WHERE i.indrelid IN {tables}"
        )
    )
    constraints = conn.execute(
        text(f"SELECT conname FROM pg_constraint WHERE conrelid IN {tables} AND contype <> 'n'")
    )
    return set(indexes.scalars()), set(constraints.scalars())


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


class _Seed:
    """One account, one acceptance and one pending sign-up request, committed."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.user_id = f"g00-{uuid4().hex[:8]}"
        self.email = f"{self.user_id}@example.org"

    def run(self, sql: str, **params: object) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(sql), {"u": self.user_id, "e": self.email, **params})

    def create(self) -> None:
        self.run(
            "INSERT INTO users (email, user_id, role, timezone, locale, is_initial_admin)"
            " VALUES (:e, :u, 'user', 'UTC', 'en', false)"
        )
        self.run(
            "INSERT INTO terms_acceptances (user_id, version, source) VALUES (:u, 'v1', 'login')"
        )
        self.run(
            "INSERT INTO email_signup_requests (email, token_hash, expires_at)"
            " VALUES (:e, :h, now() + interval '1 hour')",
            h=uuid4().hex * 2,
        )

    def set_terms(self, value: str | None) -> None:
        self.run("UPDATE terms_acceptances SET host_profile = :v WHERE user_id = :u", v=value)

    def add_row(self) -> None:
        self.run(
            "INSERT INTO account_host_profiles (user_id, host_profile, state, started_via)"
            " VALUES (:u, 'second', 'active', 'signup')"
        )

    def delete_row(self) -> None:
        self.run("DELETE FROM account_host_profiles WHERE user_id = :u")

    def cleanup(self) -> None:
        self.run("DELETE FROM email_signup_requests WHERE email = :e")
        self.run("DELETE FROM users WHERE user_id = :u")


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


def test_the_revision_id() -> None:
    assert G00_REV == HOST_PROFILE_ACCESS_REVISION
    assert len(G00_REV) <= 32
    assert PRIOR_REV == "f99_3378_workspace_kind"


def test_upgrade_adds_the_table_and_the_two_columns(seed: _Seed) -> None:
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        before = _existing_objects(conn)
    _upgrade(G00_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == PRESENT
        for table, column, value in (
            ("terms_acceptances", "user_id", seed.user_id),
            ("email_signup_requests", "email", seed.email),
        ):
            stored = conn.execute(
                text(f"SELECT host_profile FROM {table} WHERE {column} = :v"), {"v": value}
            ).all()
            assert [tuple(row) for row in stored] == [(None,)]
        after = _existing_objects(conn)
        assert after == before
        assert _KEPT_INDEXES <= after[0]
        assert _KEPT_CONSTRAINTS <= after[1]
        assert conn.scalar(text("SELECT count(*) FROM account_host_profiles")) == 0


def test_upgrade_can_be_run_again(seed: _Seed) -> None:
    _upgrade(G00_REV)
    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    _upgrade(G00_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == PRESENT
        assert _version(conn) == G00_REV


def test_downgrade_drops_everything_when_no_row_needs_it(seed: _Seed) -> None:
    _upgrade(G00_REV)
    seed.run("UPDATE email_signup_requests SET host_profile = 'second' WHERE email = :e")
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        assert _version(conn) == PRIOR_REV


def test_downgrade_refuses_while_an_account_has_a_row(seed: _Seed) -> None:
    _upgrade(G00_REV)
    seed.add_row()
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == PRESENT
        assert _version(conn) == G00_REV
    seed.delete_row()
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT


def test_downgrade_refuses_while_an_acceptance_names_a_profile(seed: _Seed) -> None:
    _upgrade(G00_REV)
    seed.set_terms("second")
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == PRESENT
        assert _version(conn) == G00_REV
    seed.set_terms(None)
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT


def test_a_lower_target_is_refused_before_anything_changes(seed: _Seed) -> None:
    """Below f99 too: f99's floor runs after g00's objects are gone."""
    target = "f98_3346_memory_source"
    _upgrade(G00_REV)
    seed.add_row()
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade(target)
    with seed.engine.begin() as conn:
        assert _shape(conn) == PRESENT
        assert "host_profile_id" in _columns(conn, "workspaces")
        assert _version(conn) == G00_REV
    seed.delete_row()
    _downgrade(target)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        assert "host_profile_id" not in _columns(conn, "workspaces")
        assert _version(conn) == target


#: The backend that waits for ACCESS EXCLUSIVE on ``users`` behind ``:holder``.
_WAITS_FOR_USERS = text(
    "SELECT pid FROM pg_locks WHERE NOT granted AND locktype = 'relation'"
    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    " AND relation = 'users'::regclass AND mode = 'AccessExclusiveLock'"
    " AND :holder = ANY (pg_blocking_pids(pid))"
)
_HELD_EXCLUSIVELY = text(
    "SELECT relation::regclass::text FROM pg_locks WHERE granted AND locktype = 'relation'"
    " AND pid = :pid AND mode = 'AccessExclusiveLock'"
)


def test_downgrade_waits_for_users_and_does_not_deadlock_with_a_request(seed: _Seed) -> None:
    """The order of the terms record: a row lock on ``users``, then a read of
    ``terms_acceptances``. The request goes on while the downgrade waits."""
    _upgrade(G00_REV)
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
        holder = request.scalar(text("SELECT pg_backend_pid()"))
        request.execute(
            text("SELECT user_id FROM users WHERE user_id = :u FOR UPDATE"), {"u": seed.user_id}
        ).one()
        worker.start()
        try:
            waiter = None
            deadline = time.monotonic() + 20
            while waiter is None and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
                waiter = watch.scalar(_WAITS_FOR_USERS, {"holder": holder})
                watch.rollback()
            assert waiter is not None, errors
            # Longer than ``deadlock_timeout`` (1 s): a cycle fails as one here.
            request.execute(text("SET LOCAL lock_timeout = '5s'"))
            version = request.scalar(
                text("SELECT version FROM terms_acceptances WHERE user_id = :u"),
                {"u": seed.user_id},
            )
            assert version == "v1"
            # Still the downgrade that waits, and it blocks nobody meanwhile.
            assert watch.scalar(_WAITS_FOR_USERS, {"holder": holder}) == waiter, errors
            assert watch.scalars(_HELD_EXCLUSIVELY, {"pid": waiter}).all() == []
            watch.rollback()
        finally:
            request.rollback()
            worker.join(40)
    assert not worker.is_alive()
    assert errors == []
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        assert _version(conn) == PRIOR_REV
