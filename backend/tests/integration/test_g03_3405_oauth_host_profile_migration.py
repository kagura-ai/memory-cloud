"""DB contract for g03 (#3405): the host profile and the grant id of the OAuth tables.

- upgrade adds seven nullable columns without a default and nothing else; it
  can be run again; the statements of the previous release run on the new schema;
- the upgrade commits after each table: a lock wait past the timeout keeps the
  revision before and the tables already changed, and a rerun finishes;
- downgrade refuses, before changing anything, while a row of any of the four
  tables has a ``host_profile_id``, also when the target is a lower revision and
  also when the value was committed while the downgrade waited for the tables;
  otherwise it drops the columns. A grant id does not hold it.
"""

from __future__ import annotations

import importlib.util
import threading
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from alembic import command
from db.migration_helpers import OAUTH_HOST_PROFILE_REVISION
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)
from tests.integration.test_f70_3055_commit_point_lock_db import _lock_timeout
from tests.integration.test_g01_3401_terms_source_start_migration import _waiter

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / f"{OAUTH_HOST_PROFILE_REVISION}.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_oauth_host_profile", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
G03_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_G00_REV = "g00_3385_host_profile_access"
_REFUSAL = "cannot go below g03_"
_TABLES = ("oauth_clients", "oauth_authorization_codes", "oauth_device_codes", "oauth_tokens")
_GRANT_TABLES = _TABLES[1:]
_PROFILE_COLUMN = ("character varying", 64, "YES", None)
_GRANT_COLUMN = ("uuid", None, "YES", None)

ABSENT = {table: {} for table in _TABLES}
PRESENT = {
    "oauth_clients": {"host_profile_id": _PROFILE_COLUMN},
    **{
        table: {"host_profile_id": _PROFILE_COLUMN, "grant_id": _GRANT_COLUMN}
        for table in _GRANT_TABLES
    },
}


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _shape(conn: Connection) -> dict[str, dict[str, tuple]]:
    """The two columns of each table as the catalog shows them."""
    found: dict[str, dict[str, tuple]] = {table: {} for table in _TABLES}
    rows = conn.execute(
        text(
            "SELECT table_name, column_name, data_type, character_maximum_length,"
            " is_nullable, column_default FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = ANY(:tables)"
            " AND column_name IN ('host_profile_id', 'grant_id')"
        ),
        {"tables": list(_TABLES)},
    )
    for table, column, *shape in rows:
        found[table][column] = tuple(shape)
    return found


def _objects(conn: Connection) -> set[tuple[str, str]]:
    """Every index and every constraint of the four tables."""
    constraints = conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid::regclass::text = ANY(:tables)"
        ),
        {"tables": list(_TABLES)},
    )
    indexes = conn.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = ANY(:tables)"),
        {"tables": list(_TABLES)},
    )
    return {tuple(row) for row in [*constraints, *indexes]}


#: The writes of the previous release, in the order of the foreign keys: they name
#: the columns of its schema only.
_INSERTS = {
    "oauth_clients": (
        "INSERT INTO oauth_clients (client_id, client_secret_hash, client_name, redirect_uris,"
        " grant_types, response_types, scope, token_endpoint_auth_method, provider)"
        " VALUES (:key, '', 'Client', '[]', '[\"authorization_code\"]', '[\"code\"]',"
        " 'memory:read', 'none', 'custom')"
    ),
    "oauth_authorization_codes": (
        "INSERT INTO oauth_authorization_codes (code, client_id, user_id, redirect_uri, scope,"
        " resource, expires_at) VALUES (:key, :key, :key, 'https://client.example.org/callback',"
        " 'memory:read', NULL, now())"
    ),
    "oauth_device_codes": (
        "INSERT INTO oauth_device_codes (device_code, user_code, client_id, user_id, scope,"
        " expires_at) VALUES (:key, right(:key, 8), :key, :key, 'memory:read', now())"
    ),
    "oauth_tokens": (
        "INSERT INTO oauth_tokens (client_id, user_id, token_type, access_token, refresh_token,"
        " scope, revoked, expires_in, resource)"
        " VALUES (:key, :key, 'Bearer', :key, 'r-' || :key, 'memory:read', false, 3600, NULL)"
    ),
}
_READS = {
    "oauth_clients": "SELECT client_id, client_name, scope FROM oauth_clients",
    "oauth_authorization_codes": "SELECT client_id, code, user_id FROM oauth_authorization_codes",
    "oauth_device_codes": "SELECT client_id, user_code, user_id FROM oauth_device_codes",
    "oauth_tokens": "SELECT client_id, access_token, user_id FROM oauth_tokens",
}


#: Rows this module wrote: an earlier revision adds a client of its own.
_OWN_ROWS = "client_id LIKE 'g03-%'"


class _Seed:
    """One account and one row of each OAuth table, committed."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.key = f"g03-{uuid4().hex[:8]}"

    def create(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (email, user_id, role, timezone, locale, is_initial_admin)"
                    " VALUES (:e, :u, 'user', 'UTC', 'en', false)"
                ),
                {"u": self.key, "e": f"{self.key}@example.org"},
            )
        self.write(self.key)

    def write(self, key: str) -> None:
        """One row of each table, by the statements of the previous release."""
        with self.engine.begin() as conn:
            for statement in _INSERTS.values():
                conn.execute(text(statement), {"key": key})

    def read(self, key: str) -> dict[str, list[tuple]]:
        """The rows of ``key``, by the statements of the previous release."""
        with self.engine.begin() as conn:
            return {
                table: [
                    tuple(row)
                    for row in conn.execute(
                        text(f"{statement} WHERE client_id = :key"), {"key": key}
                    )
                ]
                for table, statement in _READS.items()
            }

    def set_profile(self, table: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(f"UPDATE {table} SET host_profile_id = 'second' WHERE client_id = :key"),
                {"key": self.key},
            )

    def set_grant_ids(self) -> None:
        with self.engine.begin() as conn:
            for table in _GRANT_TABLES:
                conn.execute(text(f"UPDATE {table} SET grant_id = gen_random_uuid()"))

    def values(self) -> dict[str, list[tuple]]:
        """The new columns of the rows of this module."""
        with self.engine.begin() as conn:
            return {
                table: [
                    tuple(row)
                    for row in conn.execute(
                        text(
                            f"SELECT {', '.join(PRESENT[table])} FROM {table}"
                            f" WHERE {_OWN_ROWS} ORDER BY client_id"
                        )
                    )
                ]
                for table in _TABLES
            }

    def cleanup(self) -> None:
        with self.engine.begin() as conn:
            for table in reversed(_TABLES):
                conn.execute(text(f"DELETE FROM {table} WHERE {_OWN_ROWS}"))
            conn.execute(text("DELETE FROM users WHERE user_id = :u"), {"u": self.key})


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


def _assert_as_upgraded(engine: Engine) -> None:
    with engine.begin() as conn:
        assert _shape(conn) == PRESENT
        assert _version(conn) == G03_REV


def test_the_revision_id() -> None:
    assert G03_REV == OAUTH_HOST_PROFILE_REVISION == "g03_3405_oauth_host_profile"
    assert len(G03_REV) <= 32
    assert PRIOR_REV == "g02_3393_reranker_key_notice"
    assert _MODULE._TABLES == _TABLES
    assert _MODULE._GRANT_TABLES == _GRANT_TABLES


def test_upgrade_adds_the_seven_columns(seed: _Seed) -> None:
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        objects = _objects(conn)
    assert len(objects) > len(_TABLES)
    before = seed.read(seed.key)

    _upgrade(G03_REV)

    _assert_as_upgraded(seed.engine)
    with seed.engine.begin() as conn:
        assert _objects(conn) == objects
    assert seed.read(seed.key) == before
    assert seed.values() == {
        "oauth_clients": [(None,)],
        **{table: [(None, None)] for table in _GRANT_TABLES},
    }


def test_upgrade_can_be_run_again(seed: _Seed) -> None:
    _upgrade(G03_REV)
    seed.set_grant_ids()
    before = seed.values()
    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), PRIOR_REV)
    _upgrade(G03_REV)
    _assert_as_upgraded(seed.engine)
    assert seed.values() == before


def test_the_statements_of_the_previous_release_run_on_the_new_schema(seed: _Seed) -> None:
    _upgrade(G03_REV)
    fresh = f"g03-{uuid4().hex[:8]}"
    seed.write(fresh)
    read = seed.read(fresh)
    assert {table: len(rows) for table, rows in read.items()} == dict.fromkeys(_TABLES, 1)
    assert seed.values() == {
        "oauth_clients": [(None,)] * 2,
        **{table: [(None, None)] * 2 for table in _GRANT_TABLES},
    }


def test_downgrade_drops_the_columns_when_no_row_has_a_profile(seed: _Seed) -> None:
    _upgrade(G03_REV)
    seed.set_grant_ids()
    before = seed.read(seed.key)
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        assert _version(conn) == PRIOR_REV
    assert seed.read(seed.key) == before


@pytest.mark.parametrize("table", _TABLES)
def test_downgrade_refuses_while_a_row_has_a_profile(seed: _Seed, table: str) -> None:
    _upgrade(G03_REV)
    seed.set_profile(table)
    before = seed.values()
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade(PRIOR_REV)
    _assert_as_upgraded(seed.engine)
    assert seed.values() == before
    assert before[table][0][0] == "second"
    # The clean-up of the fixture upgrades: nothing holds a later downgrade.
    with seed.engine.begin() as conn:
        conn.execute(text(f"UPDATE {table} SET host_profile_id = NULL"))
    _downgrade(PRIOR_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT


def test_a_lower_target_is_refused_before_anything_changes(seed: _Seed) -> None:
    _upgrade(G03_REV)
    seed.set_profile("oauth_tokens")
    with pytest.raises(RuntimeError, match=_REFUSAL):
        _downgrade(_G00_REV)
    _assert_as_upgraded(seed.engine)
    with seed.engine.begin() as conn:
        # The CHECK of the revision below is still the one that revision wrote.
        definition = conn.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conname = 'valid_terms_acceptance_source'"
            )
        )
    assert "'start'" in definition


def test_a_downgrade_below_the_revision_does_not_run_offline(seed: _Seed) -> None:
    _upgrade(G03_REV)
    with pytest.raises(RuntimeError, match="does not run offline"), _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), f"{G03_REV}:{PRIOR_REV}", sql=True)
    _assert_as_upgraded(seed.engine)


def test_a_lower_target_runs_when_no_row_holds_it(seed: _Seed) -> None:
    """The revisions below ask again after the columns are gone."""
    _upgrade(G03_REV)
    _downgrade(_G00_REV)
    with seed.engine.begin() as conn:
        assert _shape(conn) == ABSENT
        assert _version(conn) == _G00_REV


def test_a_lock_timeout_keeps_the_revision_before_and_the_rerun_finishes(seed: _Seed) -> None:
    """The tables before the one that waits keep their columns."""
    with seed.engine.connect() as blocker:
        blocker.execute(text("LOCK TABLE oauth_device_codes IN ACCESS SHARE MODE"))
        try:
            with pytest.raises(DBAPIError) as excinfo, _lock_timeout("300ms"):
                _upgrade(G03_REV)
        finally:
            blocker.rollback()
    assert getattr(excinfo.value.orig, "sqlstate", None) == "55P03"
    with seed.engine.begin() as conn:
        assert _version(conn) == PRIOR_REV
        assert _shape(conn) == {
            table: PRESENT[table] if table in ("oauth_clients", "oauth_authorization_codes") else {}
            for table in _TABLES
        }

    _upgrade(G03_REV)
    _assert_as_upgraded(seed.engine)


class _Running:
    """An alembic command in a thread of its own, and what it raised."""

    def __init__(self, run) -> None:
        self.errors: list[BaseException] = []

        def _target() -> None:
            try:
                with _lock_timeout("30s"):
                    run()
            except BaseException as exc:  # reported by the main thread
                self.errors.append(exc)

        self.worker = threading.Thread(target=_target, daemon=True)


def _granted(watch: Connection, pid: int) -> set[str]:
    """The four tables ``pid`` holds a lock on."""
    held = watch.scalars(
        text(
            "SELECT DISTINCT relation::regclass::text FROM pg_locks"
            " WHERE granted AND locktype = 'relation' AND pid = :pid"
        ),
        {"pid": pid},
    )
    found = set(held) & set(_TABLES)
    watch.rollback()
    return found


@pytest.mark.parametrize("table", _TABLES)
def test_the_upgrade_holds_no_other_table_while_it_waits(seed: _Seed, table: str) -> None:
    running = _Running(lambda: _upgrade(G03_REV))
    with seed.engine.connect() as request, seed.engine.connect() as watch:
        # Ends the request if the test stops early: no lock outlives it.
        request.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
        request.commit()
        request.execute(text(f"LOCK TABLE {table} IN ACCESS SHARE MODE"))
        running.worker.start()
        try:
            waiter = _waiter(watch, request, table, running.worker)
            assert waiter, running.errors
            assert _granted(watch, waiter) == set()
        finally:
            request.rollback()
            running.worker.join(40)
    assert not running.worker.is_alive()
    assert running.errors == []
    _assert_as_upgraded(seed.engine)


def test_the_revision_before_is_committed_while_the_upgrade_waits() -> None:
    """An upgrade of several revisions waits for a table with those below applied."""
    _reset_alembic_state()
    engine = _sync_engine()
    running = _Running(lambda: _upgrade(G03_REV))
    try:
        _upgrade(_G00_REV)
        with engine.connect() as request, engine.connect() as watch:
            request.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
            request.commit()
            request.execute(text("LOCK TABLE oauth_clients IN ACCESS SHARE MODE"))
            running.worker.start()
            try:
                assert _waiter(watch, request, "oauth_clients", running.worker), running.errors
                assert _version(watch) == PRIOR_REV
            finally:
                request.rollback()
                running.worker.join(40)
        assert not running.worker.is_alive()
        assert running.errors == []
        _assert_as_upgraded(engine)
    finally:
        try:
            _upgrade("head")
        finally:
            engine.dispose()


def test_a_row_committed_while_the_downgrade_waits_is_seen_under_the_lock(seed: _Seed) -> None:
    """The first probe cannot see the uncommitted value; the one under the lock does."""
    _upgrade(G03_REV)
    running = _Running(lambda: _downgrade(PRIOR_REV))
    with seed.engine.connect() as request, seed.engine.connect() as watch:
        request.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
        request.commit()
        request.execute(text("UPDATE oauth_tokens SET host_profile_id = 'second'"))
        running.worker.start()
        try:
            assert _waiter(watch, request, "oauth_tokens", running.worker), running.errors
            request.commit()
        finally:
            request.rollback()
            running.worker.join(40)
    assert not running.worker.is_alive()
    (error,) = running.errors
    assert isinstance(error, RuntimeError)
    assert _REFUSAL in str(error)
    _assert_as_upgraded(seed.engine)
    assert seed.values()["oauth_tokens"] == [("second", None)]
