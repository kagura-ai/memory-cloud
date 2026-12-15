"""#3165 (f85): the partial index ``idx_mae_context_occurred``.

1. The upgrade builds a valid index on ``memory_access_events (context_id,
   occurred_at)`` whose predicate is ``context_id IS NOT NULL`` ("who read
   context C"), without rewriting the table.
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

REVISION = "f85_3165_mae_context_idx"
BEFORE = "f83_3166_ophist_time_idx"
INDEX = "idx_mae_context_occurred"
_DEFINITION = (
    "CREATE INDEX idx_mae_context_occurred ON public.memory_access_events "
    "USING btree (context_id, occurred_at) WHERE (context_id IS NOT NULL)"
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
    return int(conn.scalar(text("SELECT pg_relation_filenode('memory_access_events')")))


def test_f85_upgrade_rerun_invalid_leftover_and_downgrade() -> None:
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
