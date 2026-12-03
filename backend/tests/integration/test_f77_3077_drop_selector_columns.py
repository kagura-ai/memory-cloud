"""#3077 (f77): the two recall-selector columns leave ``context_search_configs``.

1. The upgrade drops ``llm_selector_enabled`` and ``llm_selector_enabled_at``
   and takes no lock on another table: it runs while ``contexts``,
   ``workspaces`` and ``users`` are held in ``ACCESS EXCLUSIVE`` by another
   transaction. A row that existed keeps its other values.
2. On a table without the columns (a database built by ``create_all``, or a
   rerun after an interrupted upgrade) the upgrade is a no-op.
3. The downgrade adds both back with the shape f06 gave them (BOOLEAN NOT NULL
   DEFAULT false, a nullable TIMESTAMPTZ); a row that existed reads false /
   NULL. On a table that already has them it is a no-op. The upgrade runs
   again.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f77_3077_drop_selector_columns"
BEFORE = "f76_3091_turn_rows_index"

_INSERT_CONFIG = (
    "INSERT INTO context_search_configs "
    "(context_id, semantic_weight, bm25_weight, fetch_factor, use_rerank, "
    "embedding_model, embedding_dimensions) "
    "VALUES (:id, 0.6, 0.4, 7, false, 'text-embedding-3-small', 512)"
)
_SELECT_KEPT = "SELECT fetch_factor FROM context_search_configs WHERE context_id = :id"
_SELECT_SELECTOR = (
    "SELECT llm_selector_enabled, llm_selector_enabled_at "
    "FROM context_search_configs WHERE context_id = :id"
)


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'context_search_configs' "
            "AND column_name IN ('llm_selector_enabled', 'llm_selector_enabled_at')"
        )
    ).all()
    return {name: (nullable, data_type, default) for name, nullable, data_type, default in rows}


def _assert_f06_shape(conn) -> None:
    columns = _columns(conn)
    assert set(columns) == {"llm_selector_enabled", "llm_selector_enabled_at"}
    nullable, data_type, default = columns["llm_selector_enabled"]
    assert (nullable, data_type) == ("NO", "boolean")
    assert default == "false"
    assert columns["llm_selector_enabled_at"] == ("YES", "timestamp with time zone", None)


def _stamp(engine, revision: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": revision})


def test_f77_drops_the_columns_reruns_and_downgrades() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    workspace_id = uuid.uuid4()
    context_id = uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.begin() as conn:
            _assert_f06_shape(conn)
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, 'f77-migration-test', 'free')"
                ),
                {"id": workspace_id, "name": f"f77-{workspace_id.hex[:8]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO contexts (id, workspace_id, name, created_by) "
                    "VALUES (:id, :ws, :name, 'f77-migration-test')"
                ),
                {"id": context_id, "ws": workspace_id, "name": f"f77-{context_id.hex[:8]}"},
            )
            conn.execute(text(_INSERT_CONFIG), {"id": context_id})
            conn.execute(
                text(
                    "UPDATE context_search_configs "
                    "SET llm_selector_enabled = true, llm_selector_enabled_at = now() "
                    "WHERE context_id = :id"
                ),
                {"id": context_id},
            )

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(
                text("LOCK TABLE contexts, workspaces, users IN ACCESS EXCLUSIVE MODE")
            )
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.scalar(text(_SELECT_KEPT), {"id": context_id}) == 7, "the row survives"

        # A table without the columns: the upgrade is a no-op.
        _stamp(engine, BEFORE)
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.scalar(text(_SELECT_KEPT), {"id": context_id}) == 7

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            _assert_f06_shape(conn)
            row = conn.execute(text(_SELECT_SELECTOR), {"id": context_id}).one()
            assert tuple(row) == (False, None), "the old default, no stored value comes back"
            assert conn.scalar(text(_SELECT_KEPT), {"id": context_id}) == 7

        # A table that already has them: the downgrade is a no-op.
        _stamp(engine, REVISION)
        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            _assert_f06_shape(conn)

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.scalar(text(_SELECT_KEPT), {"id": context_id}) == 7
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()
            holder.dispose()
