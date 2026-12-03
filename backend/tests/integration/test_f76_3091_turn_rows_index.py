"""#3091 (f76): the partial index ``idx_memories_turns_live``.

1. The upgrade builds a valid index on ``memories (workspace_id, context_id,
   created_at)`` whose predicate is ``deleted_at IS NULL AND source =
   'conversation_turn'``, without rewriting the table.
2. A rerun with the version stamped back at the revision below is a no-op; an
   INVALID leftover of the index (an interrupted concurrent build) is rebuilt.
3. The downgrade drops the index; the upgrade builds it again.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

from alembic import command
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _downgrade_to,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f76_3091_turn_rows_index"
BEFORE = "f75_3095_context_mark_setting"
INDEX = "idx_memories_turns_live"
_DEFINITION = (
    "CREATE INDEX idx_memories_turns_live ON public.memories USING btree "
    "(workspace_id, context_id, created_at) WHERE ((deleted_at IS NULL) "
    "AND ((source)::text = 'conversation_turn'::text))"
)


def _index(conn: Connection) -> tuple[bool, str] | None:
    row = conn.execute(
        text(
            "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n"
        ),
        {"n": INDEX},
    ).first()
    return (row[0], row[1]) if row is not None else None


def _oid(conn: Connection) -> int:
    return int(conn.scalar(text("SELECT CAST(:n AS regclass)::oid"), {"n": INDEX}))


def _filenode(conn: Connection) -> int:
    return int(conn.scalar(text("SELECT pg_relation_filenode('memories')")))


def test_f76_upgrade_rerun_invalid_leftover_and_downgrade() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(BEFORE)
        with engine.begin() as conn:
            assert _index(conn) is None
            filenode = _filenode(conn)

        _upgrade_to(REVISION)
        with engine.begin() as conn:
            assert _index(conn) == (True, _DEFINITION)
            assert _filenode(conn) == filenode, "no table rewrite"
            built = _oid(conn)

        # A rerun after an interrupted upgrade: the valid index is kept.
        with _alembic_at_test_db():
            command.stamp(_get_alembic_config(), BEFORE)
        _upgrade_to(REVISION)
        with engine.begin() as conn:
            assert _index(conn) == (True, _DEFINITION)
            assert _oid(conn) == built, "IF NOT EXISTS: the same index"

        # An INVALID leftover of a failed concurrent build is dropped and rebuilt.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:n AS regclass)"
                ),
                {"n": INDEX},
            )
            assert _index(conn) == (False, _DEFINITION)
        with _alembic_at_test_db():
            command.stamp(_get_alembic_config(), BEFORE)
        _upgrade_to(REVISION)
        with engine.begin() as conn:
            assert _index(conn) == (True, _DEFINITION)
            assert _oid(conn) != built, "rebuilt"

        _downgrade_to(BEFORE)
        with engine.begin() as conn:
            assert _index(conn) is None

        _upgrade_to(REVISION)
        with engine.begin() as conn:
            assert _index(conn) == (True, _DEFINITION)
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()
