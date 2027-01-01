"""DB contract for g05 (#3416): the caller scope of write receipts.

- upgrade adds ``caller_scope`` ('' for every existing receipt) and makes it part
  of the primary key, in the order of the model; it can be run again, also after
  an interrupted build and after a lock timeout at either ``ACCESS EXCLUSIVE``;
- the statements of the previous release run on the new schema;
- downgrade refuses, before changing anything, while a receipt has a scope, also
  when the target is a lower revision and also when the receipt was committed
  while the downgrade waited for the table; otherwise it puts the old key back
  and keeps every receipt.
"""

from __future__ import annotations

import importlib.util
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

from alembic import command
from db.migration_helpers import RECEIPT_CALLER_SCOPE_REVISION
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)
from tests.integration.test_f70_3055_commit_point_lock_db import _lock_timeout
from tests.integration.test_f97_3345_measurement_memory_link_migration import _WAITS_FOR
from tests.integration.test_g01_3401_terms_source_start_migration import _waiter

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / f"{RECEIPT_CALLER_SCOPE_REVISION}.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_receipt_caller_scope", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
G05_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_G03_REV = "g03_3405_oauth_host_profile"
_G02_REV = "g02_3393_reranker_key_notice"
_REFUSAL = "cannot go below g05_"
_TABLE = "memory_write_receipts"
_BUILD = "ux_memory_write_receipts_scope"
_OLD_KEY = ["context_id", "user_id", "idempotency_key"]
_NEW_KEY = ["context_id", "user_id", "caller_scope", "idempotency_key"]
_COLUMN = ("character varying", 96, "NO", "''::character varying")


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _stamp(rev: str) -> None:
    with _alembic_at_test_db():
        command.stamp(_get_alembic_config(), rev)


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _shape(conn: Connection) -> dict[str, Any]:
    """The column, the primary key and the unique indexes, as the catalog shows them."""
    column = conn.execute(
        text(
            "SELECT data_type, character_maximum_length, is_nullable, column_default"
            " FROM information_schema.columns WHERE table_schema = current_schema()"
            " AND table_name = :t AND column_name = 'caller_scope'"
        ),
        {"t": _TABLE},
    ).first()
    unique = conn.execute(
        text(
            "SELECT c.relname, i.indisprimary, i.indisvalid, ARRAY("
            "  SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(attnum, n)"
            "  JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum"
            "  ORDER BY k.n)"
            " FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE i.indrelid = CAST(:t AS regclass) AND i.indisunique ORDER BY c.relname"
        ),
        {"t": _TABLE},
    )
    return {
        "column": None if column is None else tuple(column),
        "unique": [tuple(row) for row in unique],
        "constraint": conn.scalar(
            text(
                "SELECT conname FROM pg_constraint"
                " WHERE conrelid = CAST(:t AS regclass) AND contype = 'p'"
            ),
            {"t": _TABLE},
        ),
    }


_KEY_NAME = f"{_TABLE}_pkey"
BEFORE = {
    "column": None,
    "unique": [(_KEY_NAME, True, True, _OLD_KEY)],
    "constraint": _KEY_NAME,
}
AFTER = {
    "column": _COLUMN,
    "unique": [(_KEY_NAME, True, True, _NEW_KEY)],
    "constraint": _KEY_NAME,
}
#: The index is finished and the old key still in place: the last step did not run.
BETWEEN = {
    "column": _COLUMN,
    "unique": [(_KEY_NAME, True, True, _OLD_KEY), (_BUILD, False, True, _NEW_KEY)],
    "constraint": _KEY_NAME,
}

# The statements of the previous release: they name three key columns.
_CLAIM = text(
    f"INSERT INTO {_TABLE} (context_id, user_id, idempotency_key, request_hash)"
    " VALUES (:ctx, :u, :key, 'h') ON CONFLICT DO NOTHING RETURNING idempotency_key"
)
_CLOSE = text(
    f"UPDATE {_TABLE} SET memory_id = :mem, measurement_ids = ARRAY[]::uuid[]"
    " WHERE context_id = :ctx AND user_id = :u AND idempotency_key = :key"
)
_FIND = text(
    f"SELECT request_hash, memory_id FROM {_TABLE}"
    " WHERE context_id = :ctx AND user_id = :u AND idempotency_key = :key"
)
_SCOPED = text(
    f"INSERT INTO {_TABLE}"
    " (context_id, user_id, caller_scope, idempotency_key, request_hash, memory_id)"
    " VALUES (:ctx, :u, :scope, :key, 'h', :mem)"
)


class _Seed:
    """One context with two memories and a receipt for each, committed."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.ids: dict[str, Any] = {
            "ws": uuid4(),
            "ctx": uuid4(),
            "mem": uuid4(),
            "mem2": uuid4(),
            "u": f"g05-{uuid4().hex[:8]}",
        }

    def create(self) -> None:
        with self.engine.begin() as conn:
            for sql in (
                "INSERT INTO workspaces (id, name, owner_user_id, plan_name)"
                " VALUES (:ws, :u, :u, 'free')",
                "INSERT INTO contexts (id, workspace_id, name, created_by)"
                " VALUES (:ctx, :ws, :u, :u)",
            ):
                conn.execute(text(sql), self.ids)
            for memory in ("mem", "mem2"):
                conn.execute(
                    text(
                        "INSERT INTO memories (id, user_id, workspace_id, context_id, summary,"
                        " content, type, importance, confidence, scope, embedding_status, client,"
                        " source, long_term, access_count) VALUES (:id, :u, :ws, :ctx, 's', 'c',"
                        " 'note', 0.5, 1.0, 'working', 'success', 'test', 'mcp_remember', false, 0)"
                    ),
                    {**self.ids, "id": self.ids[memory]},
                )
                self.write(conn, memory)

    def write(self, conn: Connection, key: str, memory: str | None = None) -> None:
        """A receipt, by the statements of the previous release."""
        values = {**self.ids, "key": key, "mem": self.ids[memory or key]}
        assert conn.scalar(_CLAIM, values) == key
        conn.execute(_CLOSE, values)

    def scoped(self, conn: Connection, scope: str = "client", key: str = "mem") -> None:
        conn.execute(_SCOPED, {**self.ids, "scope": scope, "key": key})

    def keys(self, conn: Connection) -> list[str]:
        return list(
            conn.scalars(
                text(f"SELECT idempotency_key FROM {_TABLE} WHERE user_id = :u ORDER BY 1"),
                self.ids,
            )
        )

    def scopes(self, conn: Connection) -> list[tuple[str, str]]:
        rows = conn.execute(
            text(
                f"SELECT caller_scope, idempotency_key FROM {_TABLE} WHERE user_id = :u"
                " ORDER BY 1, 2"
            ),
            self.ids,
        )
        return [(row[0], row[1]) for row in rows]

    def drop_scoped(self) -> None:
        """Nothing a later downgrade of this database would be refused for."""
        with self.engine.begin() as conn:
            if _shape(conn)["column"] is not None:
                conn.execute(text(f"DELETE FROM {_TABLE} WHERE caller_scope <> ''"))

    def cleanup(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM memories WHERE context_id = :ctx"), self.ids)
            conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), self.ids)


@pytest.fixture
def seed() -> Iterator[_Seed]:
    """A schema at the prior revision with two receipts; left at head."""
    _reset_alembic_state()
    engine = _sync_engine()
    seeded = _Seed(engine)
    try:
        _upgrade(PRIOR_REV)
        seeded.create()
        yield seeded
    finally:
        try:
            seeded.drop_scoped()
            _upgrade("head")
            seeded.cleanup()
        finally:
            engine.dispose()


def _assert_at(engine: Engine, revision: str, shape: dict[str, Any]) -> None:
    with engine.begin() as conn:
        assert _version(conn) == revision
        assert _shape(conn) == shape


class _Running:
    """An alembic command in a thread of its own, and what it raised."""

    def __init__(self, run: Callable[[], None], lock_timeout: str = "30s") -> None:
        self.errors: list[BaseException] = []

        def _target() -> None:
            try:
                with _lock_timeout(lock_timeout):
                    run()
            except BaseException as exc:  # reported by the main thread
                self.errors.append(exc)

        self.worker = threading.Thread(target=_target, daemon=True)

    def join(self) -> None:
        self.worker.join(60)
        assert not self.worker.is_alive()


def _request(conn: Connection) -> None:
    """Prepare a connection that keeps a transaction open: it ends if the test stops early."""
    conn.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
    conn.commit()


# --------------------------------------------------------------------- upgrade


def test_the_revision_ids() -> None:
    assert G05_REV == RECEIPT_CALLER_SCOPE_REVISION == "g05_3416_receipt_caller_scope"
    assert len(G05_REV) <= 32
    assert PRIOR_REV == "g04_3410_oauth_grant_id_index"


def test_upgrade_scopes_the_key_and_keeps_the_receipts(seed: _Seed) -> None:
    _assert_at(seed.engine, PRIOR_REV, BEFORE)
    _upgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)
    with seed.engine.begin() as conn:
        assert seed.scopes(conn) == [("", "mem"), ("", "mem2")]
        # One key in two scopes, and once in each.
        seed.scoped(conn, "a")
        seed.scoped(conn, "b")
    with pytest.raises(IntegrityError), seed.engine.begin() as conn:
        seed.scoped(conn, "a")
    with seed.engine.begin() as conn:
        # Every receipt still goes with its memory, whatever its scope.
        conn.execute(text("DELETE FROM memories WHERE id = :mem"), seed.ids)
        assert seed.scopes(conn) == [("", "mem2")]


def test_upgrade_can_be_run_again(seed: _Seed) -> None:
    _upgrade(G05_REV)
    with seed.engine.begin() as conn:
        seed.scoped(conn)
        before = seed.scopes(conn)
    _stamp(PRIOR_REV)
    _upgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)
    with seed.engine.begin() as conn:
        assert seed.scopes(conn) == before


def test_an_interrupted_build_is_built_again(seed: _Seed) -> None:
    with seed.engine.begin() as conn:
        conn.execute(
            text(f"ALTER TABLE {_TABLE} ADD COLUMN caller_scope VARCHAR(96) NOT NULL DEFAULT ''")
        )
        conn.execute(text(f"CREATE UNIQUE INDEX {_BUILD} ON {_TABLE} ({', '.join(_NEW_KEY)})"))
        conn.execute(
            text(
                "UPDATE pg_index SET indisvalid = false"
                f" WHERE indexrelid = CAST('{_BUILD}' AS regclass)"
            )
        )
    _upgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)
    with seed.engine.begin() as conn:
        assert seed.scopes(conn) == [("", "mem"), ("", "mem2")]


def test_a_timeout_at_the_column_changes_nothing(seed: _Seed) -> None:
    with seed.engine.connect() as write:
        _request(write)
        seed.write(write, "open", "mem")
        try:
            with pytest.raises(DBAPIError) as excinfo, _lock_timeout("300ms"):
                _upgrade(G05_REV)
        finally:
            write.rollback()
    assert getattr(excinfo.value.orig, "sqlstate", None) == "55P03"
    _assert_at(seed.engine, PRIOR_REV, BEFORE)
    _upgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)


def test_a_timeout_at_the_key_keeps_the_finished_index(seed: _Seed) -> None:
    """A write that starts during the build holds the last step back: the old key
    stays, and the rerun only replaces it."""
    running = _Running(lambda: _upgrade(G05_REV), lock_timeout="2s")
    with (
        seed.engine.connect() as reader,
        seed.engine.connect() as write,
        seed.engine.connect() as watch,
    ):
        for conn in (reader, write):
            _request(conn)
        # A snapshot and no lock on the receipts: only the build waits for it.
        reader.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        holder = reader.scalar(text("SELECT pg_backend_pid() FROM alembic_version"))
        running.worker.start()
        try:
            waiter = None
            deadline = time.monotonic() + 30
            while waiter is None and running.worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
                waiter = watch.scalar(_WAITS_FOR, {"holder": holder})
                watch.rollback()
            assert waiter is not None, running.errors
            seed.write(write, "during", "mem")
            reader.rollback()
            running.join()
            (error,) = running.errors
            assert isinstance(error, DBAPIError)
            assert getattr(error.orig, "sqlstate", None) == "55P03"
            _assert_at(seed.engine, PRIOR_REV, BETWEEN)
            write.commit()
        finally:
            reader.rollback()
            write.rollback()
            running.worker.join(60)
    built = text(f"SELECT CAST('{_BUILD}' AS regclass)::oid")
    with seed.engine.begin() as conn:
        index = conn.scalar(built)

    _upgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)
    with seed.engine.begin() as conn:
        # The same index, under the name of the key.
        assert conn.scalar(text(f"SELECT CAST('{_KEY_NAME}' AS regclass)::oid")) == index
        assert seed.scopes(conn) == [("", "during"), ("", "mem"), ("", "mem2")]


def test_the_statements_of_the_previous_release_run_on_the_new_schema(seed: _Seed) -> None:
    _upgrade(G05_REV)
    values = {**seed.ids, "key": "later"}
    with seed.engine.begin() as conn:
        assert conn.scalar(_CLAIM, values) == "later"
        assert conn.execute(_CLOSE, values).rowcount == 1
    with seed.engine.begin() as conn:
        assert conn.scalar(_CLAIM, values) is None  # a retry finds the key taken
        assert [tuple(row) for row in conn.execute(_FIND, values)] == [("h", seed.ids["mem"])]
        assert seed.scopes(conn) == [("", "later"), ("", "mem"), ("", "mem2")]


# ------------------------------------------------------------------- downgrade


def test_downgrade_puts_the_old_key_back(seed: _Seed) -> None:
    _upgrade(G05_REV)
    _downgrade(PRIOR_REV)
    _assert_at(seed.engine, PRIOR_REV, BEFORE)
    with seed.engine.begin() as conn:
        assert seed.keys(conn) == ["mem", "mem2"]
    # Repeatable.
    _upgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)


def test_a_lower_target_runs_when_no_receipt_holds_it(seed: _Seed) -> None:
    """The revisions below ask again after the column is gone."""
    _upgrade(G05_REV)
    _downgrade(_G02_REV)
    _assert_at(seed.engine, _G02_REV, BEFORE)
    with seed.engine.begin() as conn:
        assert seed.keys(conn) == ["mem", "mem2"]


@pytest.mark.parametrize("target", [PRIOR_REV, _G03_REV, _G02_REV])
def test_a_scoped_receipt_refuses_before_anything_changes(seed: _Seed, target: str) -> None:
    _upgrade(G05_REV)
    with seed.engine.begin() as conn:
        seed.scoped(conn)
        before = seed.scopes(conn)
    with pytest.raises(RuntimeError, match=_REFUSAL) as excinfo:
        _downgrade(target)
    _assert_at(seed.engine, G05_REV, AFTER)
    with seed.engine.begin() as conn:
        assert seed.scopes(conn) == before == [("", "mem"), ("", "mem2"), ("client", "mem")]
        # The index of the revision below is still there.
        assert conn.scalar(text("SELECT to_regclass('ix_oauth_tokens_grant_id')")) is not None
        # The way out the refusal names.
        way_out = "DELETE FROM memory_write_receipts WHERE caller_scope <> ''"
        assert way_out in str(excinfo.value)
        conn.execute(text(way_out))
    _downgrade(PRIOR_REV)
    _assert_at(seed.engine, PRIOR_REV, BEFORE)


def test_a_receipt_committed_while_the_downgrade_waits_is_seen_under_the_lock(
    seed: _Seed,
) -> None:
    """The first probe cannot see the uncommitted receipt; the one under the lock does."""
    _upgrade(G05_REV)
    running = _Running(lambda: _downgrade(PRIOR_REV))
    with seed.engine.connect() as write, seed.engine.connect() as watch:
        _request(write)
        seed.scoped(write)
        running.worker.start()
        try:
            assert _waiter(watch, write, _TABLE, running.worker), running.errors
            write.commit()
        finally:
            write.rollback()
            running.join()
    (error,) = running.errors
    assert isinstance(error, RuntimeError)
    assert _REFUSAL in str(error)
    _assert_at(seed.engine, G05_REV, AFTER)
    with seed.engine.begin() as conn:
        assert ("client", "mem") in seed.scopes(conn)


def test_a_target_at_the_revision_is_not_refused(seed: _Seed) -> None:
    _upgrade("head")
    with seed.engine.begin() as conn:
        seed.scoped(conn)
    _downgrade(G05_REV)
    _assert_at(seed.engine, G05_REV, AFTER)


def test_a_downgrade_below_the_revision_does_not_run_offline(seed: _Seed) -> None:
    _upgrade(G05_REV)
    with pytest.raises(RuntimeError, match="does not run offline"), _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), f"{G05_REV}:{PRIOR_REV}", sql=True)
    _assert_at(seed.engine, G05_REV, AFTER)


def test_the_model_mirrors_the_key() -> None:
    """The create_all schema carries the same key (the drift test compares them)."""
    from models.memory_write_receipt import MemoryWriteReceipt

    table = MemoryWriteReceipt.__table__
    assert [column.name for column in table.primary_key] == _NEW_KEY
    column = table.c.caller_scope
    assert (str(column.type), column.nullable) == ("VARCHAR(96)", False)
    assert str(column.server_default.arg) == "''"
