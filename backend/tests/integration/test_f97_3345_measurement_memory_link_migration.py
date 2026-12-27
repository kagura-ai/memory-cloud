"""DB contract for f97 (#3345): observations attached to a memory.

- upgrade adds ``measurements.memory_id`` (existing rows stay NULL), its partial
  index and its validated foreign key, and ``memory_write_receipts``;
- an interrupted upgrade (the index left INVALID, the foreign key not there or
  not validated) is finished by running it again;
- deleting a memory takes its observations and its receipt, not the standalone
  rows;
- downgrade drops both and keeps every observation; the round trip is
  repeatable. The foreign key goes before its index.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, call
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection

from alembic import command
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)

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


class TestF97MeasurementMemoryLink:
    def test_revision_ids(self) -> None:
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

            # The cascade, and what the downgrade keeps.
            attach = text(
                "INSERT INTO measurements (id, context_id, memory_id, metric, value, measured_at)"
                " VALUES (gen_random_uuid(), :ctx, :mem, 'weight', 2, '2026-03-10 09:00')"
            )
            with engine.begin() as conn:
                conn.execute(attach, ids)
                conn.execute(
                    text(
                        "INSERT INTO memory_write_receipts (context_id, user_id, idempotency_key,"
                        " request_hash, memory_id) VALUES (:ctx, :u, 'k', 'h', :mem)"
                    ),
                    ids,
                )
            _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                assert conn.scalar(text("SELECT count(*) FROM measurements")) == 2

            _upgrade(F97_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                conn.execute(attach, ids)
                conn.execute(
                    text(
                        "INSERT INTO memory_write_receipts (context_id, user_id, idempotency_key,"
                        " request_hash, memory_id) VALUES (:ctx, :u, 'k', 'h', :mem)"
                    ),
                    ids,
                )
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

    def test_downgrade_commits_the_fk_drop_before_the_index_goes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Otherwise a failed lock wait leaves the foreign key without its index."""
        steps = MagicMock()
        for name in ("op", "commit_point", "check_downgrade_floors"):
            monkeypatch.setattr(_MODULE, name, getattr(steps, name))
        _MODULE.downgrade()
        order = [
            steps.mock_calls.index(step)
            for step in (
                call.check_downgrade_floors(),
                call.op.execute(
                    "ALTER TABLE measurements DROP CONSTRAINT IF EXISTS fk_measurements_memory"
                ),
                call.commit_point(),
                call.op.drop_index(
                    "idx_measurements_memory_id",
                    table_name="measurements",
                    postgresql_concurrently=True,
                    if_exists=True,
                ),
                call.op.drop_column("measurements", "memory_id", if_exists=True),
            )
        ]
        assert order == sorted(order)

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
            "idempotency_key",
        ]
