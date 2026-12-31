"""DB contract for f97 (#3345): observations attached to a memory.

- upgrade adds ``measurements.memory_id`` (existing rows stay NULL), its partial
  index and its validated foreign key, and ``memory_write_receipts``;
- an interrupted upgrade (the index left INVALID, the foreign key not there or
  not validated) is finished by running it again;
- deleting a memory takes its observations and its receipt, not the standalone
  rows;
- downgrade refuses, before changing anything, while an observation is attached
  (#3386), also when the target is a lower revision; otherwise it drops both
  and keeps every observation. The round trip is repeatable;
- a write that commits while the downgrade runs is refused too, and leaves the
  schema of f97 whole.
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
from db.migration_helpers import MEASUREMENT_MEMORY_REVISION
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
    / "f97_3345_measurement_memory_link.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_f97_3345_migration", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
F97_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_REFUSAL = "cannot go below f97_"


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _shape(conn: Connection) -> dict[str, object]:
    """What the revision adds, as the catalog shows it."""
    return {
        "column": conn.scalar(
            text(
                "SELECT is_nullable FROM information_schema.columns"
                " WHERE table_name = 'measurements' AND column_name = 'memory_id'"
            )
        ),
        "index_valid": conn.scalar(
            text(
                "SELECT indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
                " WHERE c.relname = 'idx_measurements_memory_id'"
            )
        ),
        "fk_validated": conn.scalar(
            text("SELECT convalidated FROM pg_constraint WHERE conname = 'fk_measurements_memory'")
        ),
        "receipts": conn.scalar(text("SELECT to_regclass('memory_write_receipts')::text")),
    }


ABSENT = {"column": None, "index_valid": None, "fk_validated": None, "receipts": None}
PRESENT = {
    "column": "YES",
    "index_valid": True,
    "fk_validated": True,
    "receipts": "memory_write_receipts",
}


def _seed(conn: Connection) -> dict[str, object]:
    ids = {
        "ws": uuid4(),
        "ctx": uuid4(),
        "mem": uuid4(),
        "old": uuid4(),
        "u": f"f97-{uuid4().hex[:8]}",
    }
    for sql in (
        "INSERT INTO workspaces (id, name, owner_user_id, plan_name) VALUES (:ws, :u, :u, 'free')",
        "INSERT INTO contexts (id, workspace_id, name, created_by) VALUES (:ctx, :ws, :u, :u)",
        "INSERT INTO memories (id, user_id, workspace_id, context_id, summary, content, type,"
        " importance, confidence, scope, embedding_status, client, source, long_term, access_count)"
        " VALUES (:mem, :u, :ws, :ctx, 's', 'c', 'note', 0.5, 1.0, 'working', 'success', 'test',"
        " 'mcp_remember', false, 0)",
        "INSERT INTO measurements (id, context_id, metric, value, measured_at)"
        " VALUES (:old, :ctx, 'weight', 1, '2026-03-10 08:00')",
    ):
        conn.execute(text(sql), ids)
    return ids


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _links(conn: Connection, ids: dict[str, object]) -> list[tuple[object, object]]:
    """The seeded context's observations in value order, with their memory."""
    rows = conn.execute(
        text("SELECT value::int, memory_id FROM measurements WHERE context_id = :ctx ORDER BY 1"),
        ids,
    )
    return [tuple(row) for row in rows]


def _above(conn: Connection) -> dict[str, object]:
    """One object of each revision above f97: f98, f99 and g00."""
    column = text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()"
        " AND table_name = :t AND column_name = :c"
    )
    return {
        "f98": conn.scalar(column, {"t": "memories", "c": "source_ref"}),
        "f98_table": conn.scalar(text("SELECT to_regclass('memory_sources')::text")),
        "f99": conn.scalar(column, {"t": "workspaces", "c": "host_profile_id"}),
        "g00": conn.scalar(text("SELECT to_regclass('account_host_profiles')::text")),
    }


ABOVE_PRESENT = {
    "f98": 1,
    "f98_table": "memory_sources",
    "f99": 1,
    "g00": "account_host_profiles",
}


_ATTACH = text(
    "INSERT INTO measurements (id, context_id, memory_id, metric, value, measured_at)"
    " VALUES (gen_random_uuid(), :ctx, :mem, 'weight', 2, '2026-03-10 09:00')"
)
_RECEIPT = text(
    "INSERT INTO memory_write_receipts (context_id, user_id, idempotency_key,"
    " request_hash, memory_id) VALUES (:ctx, :u, 'k', 'h', :mem)"
)

#: The backend that waits for a transaction of ``:holder``.
_WAITS_FOR = text(
    "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
    " AND :holder = ANY (pg_blocking_pids(pid))"
)


def _downgrade_while_a_write_commits(
    engine: Engine, ids: dict[str, object], target: str
) -> BaseException | None:
    """Downgrade with an attached observation in flight, committed once the
    downgrade waits for it. Returns what the downgrade raised."""
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            with _lock_timeout("30s"):
                _downgrade(target)
        except BaseException as exc:  # reported by the main thread
            errors.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    with engine.connect() as write, engine.connect() as watch:
        # Ends the write if the test stops early: no lock outlives it.
        write.execute(text("SET idle_in_transaction_session_timeout = '40s'"))
        write.commit()
        holder = write.scalar(text("SELECT pg_backend_pid()"))
        write.execute(_ATTACH, ids)
        worker.start()
        try:
            waiter = None
            deadline = time.monotonic() + 30
            while waiter is None and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
                waiter = watch.scalar(_WAITS_FOR, {"holder": holder})
                watch.rollback()
            assert waiter is not None, errors
            write.commit()
        finally:
            write.rollback()
            worker.join(60)
    assert not worker.is_alive()
    return errors[0] if errors else None


@pytest.fixture
def seeded() -> Iterator[tuple[Engine, dict[str, object]]]:
    """The schema at f97 with one standalone observation; left at head."""
    _reset_alembic_state()
    engine = _sync_engine()
    ids: dict[str, object] = {}
    try:
        _upgrade(F97_REV)
        with engine.begin() as conn:
            ids = _seed(conn)
        yield engine, ids
    finally:
        try:
            _upgrade("head")
            if ids:
                with engine.begin() as conn:
                    conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), ids)
                    conn.execute(text("DELETE FROM memories WHERE id = :mem"), ids)
        finally:
            engine.dispose()


class TestF97DowngradeFloor:
    """#3386: an attached observation stops a downgrade below f97."""

    @pytest.mark.parametrize(
        "decide",
        [
            "UPDATE measurements SET memory_id = NULL WHERE memory_id IS NOT NULL",
            "DELETE FROM measurements WHERE memory_id IS NOT NULL",
        ],
        ids=["detach", "delete"],
    )
    def test_refused_until_the_rows_are_decided(
        self, seeded: tuple[Engine, dict[str, object]], decide: str
    ) -> None:
        engine, ids = seeded
        with engine.begin() as conn:
            conn.execute(_ATTACH, ids)
            conn.execute(_RECEIPT, ids)

        with pytest.raises(RuntimeError, match=_REFUSAL):
            _downgrade(PRIOR_REV)
        with engine.begin() as conn:
            assert _version(conn) == F97_REV
            assert _shape(conn) == PRESENT
            assert _links(conn, ids) == [(1, None), (2, ids["mem"])]
            assert conn.scalar(text("SELECT count(*) FROM memory_write_receipts")) == 1

            conn.execute(text(decide))
            kept = [value for value, _ in _links(conn, ids)]
        assert kept == ([1, 2] if decide.startswith("UPDATE") else [1])

        _downgrade(PRIOR_REV)
        with engine.begin() as conn:
            assert _version(conn) == PRIOR_REV
            assert _shape(conn) == ABSENT
            values = conn.scalars(
                text("SELECT value::int FROM measurements WHERE context_id = :ctx ORDER BY 1"), ids
            )
            assert values.all() == kept

    def test_a_standalone_observation_does_not_refuse(
        self, seeded: tuple[Engine, dict[str, object]]
    ) -> None:
        """From the head, and below f96: the revisions under f97 ask again
        after the column is gone."""
        engine, ids = seeded
        target = "f95_3324_mcp_notice_prompt"
        _upgrade("head")
        _downgrade(target)
        with engine.begin() as conn:
            assert _version(conn) == target
            assert _shape(conn) == ABSENT
            assert (
                conn.scalar(text("SELECT count(*) FROM measurements WHERE context_id = :ctx"), ids)
                == 1
            )

    def test_a_target_at_f97_is_not_refused(self, seeded: tuple[Engine, dict[str, object]]) -> None:
        engine, ids = seeded
        _upgrade("head")
        with engine.begin() as conn:
            conn.execute(_ATTACH, ids)
        _downgrade(F97_REV)
        with engine.begin() as conn:
            assert _version(conn) == F97_REV
            assert _shape(conn) == PRESENT
            assert set(_above(conn).values()) == {None}
            assert _links(conn, ids) == [(1, None), (2, ids["mem"])]

    @pytest.mark.parametrize("target", [PRIOR_REV, "f95_3324_mcp_notice_prompt"])
    def test_a_lower_target_is_refused_before_anything_changes(
        self, seeded: tuple[Engine, dict[str, object]], target: str
    ) -> None:
        """From the head: g00, f99 and f98 still have what they added."""
        engine, ids = seeded
        _upgrade("head")
        with engine.begin() as conn:
            head = _version(conn)
            conn.execute(_ATTACH, ids)
        with pytest.raises(RuntimeError, match=_REFUSAL):
            _downgrade(target)
        with engine.begin() as conn:
            assert _version(conn) == head
            assert _above(conn) == ABOVE_PRESENT
            assert _shape(conn) == PRESENT
            assert _links(conn, ids) == [(1, None), (2, ids["mem"])]

    def test_a_write_that_commits_during_the_downgrade_is_refused(
        self, seeded: tuple[Engine, dict[str, object]]
    ) -> None:
        """The first check cannot see the row; the one under the lock does."""
        engine, ids = seeded
        error = _downgrade_while_a_write_commits(engine, ids, PRIOR_REV)
        with engine.begin() as conn:
            assert _version(conn) == F97_REV
            assert _shape(conn) == PRESENT
            assert _links(conn, ids) == [(1, None), (2, ids["mem"])]
        assert isinstance(error, RuntimeError) and _REFUSAL in str(error)

    def test_a_refusal_after_the_revisions_above_leaves_the_schema_of_f97(
        self, seeded: tuple[Engine, dict[str, object]]
    ) -> None:
        """From the head, f98's concurrent index drop waits for the write, so the
        revisions above are down when f97 refuses. An upgrade brings them back."""
        engine, ids = seeded
        _upgrade("head")
        with engine.begin() as conn:
            head = _version(conn)
        error = _downgrade_while_a_write_commits(engine, ids, PRIOR_REV)
        assert isinstance(error, RuntimeError) and _REFUSAL in str(error)
        with engine.begin() as conn:
            assert _version(conn) == F97_REV
            assert set(_above(conn).values()) == {None}
            assert _shape(conn) == PRESENT
            assert _links(conn, ids) == [(1, None), (2, ids["mem"])]
        _upgrade("head")
        with engine.begin() as conn:
            assert _version(conn) == head
            assert _above(conn) == ABOVE_PRESENT


class TestF97MeasurementMemoryLink:
    def test_revision_ids(self) -> None:
        assert F97_REV == MEASUREMENT_MEMORY_REVISION
        assert F97_REV == "f97_3345_measurement_memory_link"
        assert len(F97_REV) <= 32
        assert PRIOR_REV == "f96_3344_measurements_time_idx"

    def test_upgrade_rerun_downgrade_round_trip(self) -> None:
        _reset_alembic_state()
        ids: dict[str, object] = {}
        engine = _sync_engine()
        try:
            _upgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                ids = _seed(conn)

            _upgrade(F97_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                # No link is inferred for a row from before.
                assert conn.execute(
                    text("SELECT id, memory_id FROM measurements WHERE context_id = :ctx"), ids
                ).all() == [(ids["old"], None)]

            # An interrupted upgrade, the version still at the prior revision.
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE pg_index SET indisvalid = false"
                        " WHERE indexrelid = 'idx_measurements_memory_id'::regclass"
                    )
                )
                conn.execute(
                    text("ALTER TABLE measurements DROP CONSTRAINT fk_measurements_memory")
                )
            with _alembic_at_test_db():
                command.stamp(_get_alembic_config(), PRIOR_REV)
            _upgrade(F97_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT

            # What the downgrade keeps, once no observation is attached.
            with engine.begin() as conn:
                conn.execute(_ATTACH, ids)
                conn.execute(_RECEIPT, ids)
                conn.execute(text("UPDATE measurements SET memory_id = NULL"))
            _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                assert conn.scalar(text("SELECT count(*) FROM measurements")) == 2

            _upgrade(F97_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                # The cascade.
                conn.execute(_ATTACH, ids)
                conn.execute(_RECEIPT, ids)
                conn.execute(text("DELETE FROM memories WHERE id = :mem"), ids)
                assert conn.scalar(text("SELECT count(*) FROM memory_write_receipts")) == 0
                assert conn.scalar(text("SELECT count(*) FROM measurements")) == 2
        finally:
            _upgrade("head")
            if ids:
                with engine.begin() as conn:
                    conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), ids)
                    conn.execute(text("DELETE FROM memories WHERE id = :mem"), ids)
            engine.dispose()

    def test_the_models_mirror_it(self) -> None:
        """The create_all schema carries the same names (the drift test compares them)."""
        from models.measurement import Measurement
        from models.memory_write_receipt import MemoryWriteReceipt

        table = Measurement.__table__
        assert table.c.memory_id.nullable
        index = next(i for i in table.indexes if i.name == "idx_measurements_memory_id")
        assert [c.name for c in index.columns] == ["memory_id"]
        assert str(index.dialect_options["postgresql"]["where"]) == "memory_id IS NOT NULL"
        (fk,) = table.c.memory_id.foreign_keys
        assert (fk.constraint.name, fk.ondelete) == ("fk_measurements_memory", "CASCADE")
        assert [c.name for c in MemoryWriteReceipt.__table__.primary_key] == [
            "context_id",
            "user_id",
            "caller_scope",
            "idempotency_key",
        ]
