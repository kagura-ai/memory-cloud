"""DB contract for f93 (#3288): the merge-winner index on ``sleep_actions``
and the columns ``memories.carried_text_origin``, ``memory_revisions.text_fields``.

- upgrade builds ``idx_sleep_actions_merge_winner`` on ``(memory_id)`` for
  merge rows, valid;
- an interrupted build (the index left INVALID) is finished by running the
  upgrade again;
- downgrade drops it; the round trip is repeatable.

The revision before f93 is read from the migration module itself. Not
executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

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
    / "f93_3288_sleep_merge_winner_idx.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_f93_3288_migration", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
F93_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_INDEX = "idx_sleep_actions_merge_winner"


def _index(conn: Connection) -> tuple[bool, str] | None:
    row = conn.execute(
        text(
            "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i"
            " JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n"
        ),
        {"n": _INDEX},
    ).first()
    return None if row is None else (bool(row[0]), str(row[1]))


def _columns(conn: Connection) -> int:
    return len(
        conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns"
                " WHERE (table_name, column_name) IN (('memories', 'carried_text_origin'),"
                " ('memory_revisions', 'text_fields'))"
            )
        ).all()
    )


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


class TestF93SleepMergeWinnerIndex:
    def test_revision_ids(self) -> None:
        assert F93_REV == "f93_3288_sleep_merge_winner_idx"
        assert len(F93_REV) <= 32
        assert PRIOR_REV == "f92_3264_announcement_prompt"

    def test_upgrade_rerun_downgrade_round_trip(self) -> None:
        _reset_alembic_state()
        try:
            _upgrade(PRIOR_REV)
            engine = _sync_engine()
            with engine.begin() as conn:
                assert _index(conn) is None and _columns(conn) == 0

            _upgrade(F93_REV)
            with engine.begin() as conn:
                found = _index(conn)
                assert found is not None and _columns(conn) == 2
                valid, definition = found
                assert valid
                assert "ON public.sleep_actions" in definition
                assert "(memory_id) WHERE" in definition and "'merge'" in definition

            # An interrupted build: the index left INVALID, the version still
            # at the prior revision. Running the upgrade again finishes it.
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE pg_index SET indisvalid = false"
                        " WHERE indexrelid = 'idx_sleep_actions_merge_winner'::regclass"
                    )
                )
            with _alembic_at_test_db():
                command.stamp(_get_alembic_config(), PRIOR_REV)
            _upgrade(F93_REV)
            with engine.begin() as conn:
                found = _index(conn)
                assert found is not None and found[0]

            _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _index(conn) is None and _columns(conn) == 0

            # Repeatable.
            _upgrade(F93_REV)
            with engine.begin() as conn:
                assert _index(conn) is not None and _columns(conn) == 2
        finally:
            _upgrade("head")

    def test_existing_revisions_get_their_text_fields(self) -> None:
        """More rows than one batch; an erased field counts, other kinds stay."""
        priors = {
            1: ("updated", '{"content": "x", "tags": []}', ["content"]),
            2: ("updated", '{"summary": "x", "erased": ["content"]}', ["summary", "content"]),
            3: ("updated", '{"tags": ["a"]}', []),
            4: ("created", "{}", None),
        }
        insert = text(
            "INSERT INTO memory_revisions"
            " (memory_id, context_id, version, kind, prior, writer, actor_user_id)"
            " SELECT gen_random_uuid(), gen_random_uuid(), :n, :kind, CAST(:prior AS jsonb),"
            " 'api', 'f93-test' FROM generate_series(1, :copies)"
        )
        copies = _MODULE.BATCH_SIZE // 2
        _reset_alembic_state()
        try:
            _upgrade(PRIOR_REV)
            engine = _sync_engine()
            with engine.begin() as conn:
                # The rows' memories do not matter here: no FK check.
                conn.execute(text("SET LOCAL session_replication_role = replica"))
                for n, (kind, prior, _) in priors.items():
                    conn.execute(insert, {"n": n, "kind": kind, "prior": prior, "copies": copies})
            _upgrade(F93_REV)
            with engine.begin() as conn:
                found = conn.execute(
                    text(
                        "SELECT version, text_fields, count(*) FROM memory_revisions"
                        " WHERE actor_user_id = 'f93-test' GROUP BY 1, 2 ORDER BY 1"
                    )
                ).all()
                conn.execute(text("DELETE FROM memory_revisions WHERE actor_user_id = 'f93-test'"))
            assert [tuple(row) for row in found] == [
                (n, fields, copies) for n, (_, _, fields) in priors.items()
            ]
        finally:
            _upgrade("head")

    def test_unlogged_memories_newer_than_the_log_are_marked(self) -> None:
        """An earlier merge's copies; not the older, logged or indexed rows."""
        rows = {
            "copy": ("api", "manual", "2025-06-01", False),
            "older": ("api", "manual", "2020-01-01", False),
            "logged": ("api", "manual", "2025-06-01", True),
            "indexed": ("resource_ingest", "manual", "2025-06-01", False),
            "connector": ("api", "connector", "2025-06-01", False),
        }
        _reset_alembic_state()
        try:
            _upgrade(PRIOR_REV)
            engine = _sync_engine()
            with engine.begin() as conn:
                conn.execute(text("SET LOCAL session_replication_role = replica"))
                revision = text(
                    "INSERT INTO memory_revisions"
                    " (memory_id, context_id, version, kind, prior, writer, actor_user_id, at)"
                    " VALUES (:id, gen_random_uuid(), 1, 'created', '{}', 'api', 'f93-test', :at)"
                )
                conn.execute(revision, {"id": uuid4(), "at": "2025-01-01"})
                for name, (source, source_type, created_at, logged) in rows.items():
                    memory_id = uuid4()
                    conn.execute(
                        text(
                            "INSERT INTO memories (id, user_id, summary, content, type,"
                            " importance, scope, source, source_type, created_at,"
                            " workspace_id, context_id, embedding_status, confidence,"
                            " long_term, access_count, reference_count, client)"
                            " VALUES (:id, 'f93-test', :name, 'x', 'note', 0.5, 'persistent',"
                            " :source, :source_type, :created_at, gen_random_uuid(),"
                            " gen_random_uuid(), 'pending', 1.0, false, 0, 0, 'test')"
                        ),
                        {
                            "id": memory_id,
                            "name": name,
                            "source": source,
                            "source_type": source_type,
                            "created_at": created_at,
                        },
                    )
                    if logged:
                        conn.execute(revision, {"id": memory_id, "at": created_at})
            _upgrade(F93_REV)
            with engine.begin() as conn:
                marked = conn.execute(
                    text(
                        "SELECT summary, carried_text_origin FROM memories"
                        " WHERE user_id = 'f93-test' AND carried_text_origin IS NOT NULL"
                    )
                ).all()
                conn.execute(text("DELETE FROM memory_revisions WHERE actor_user_id = 'f93-test'"))
                conn.execute(text("DELETE FROM memories WHERE user_id = 'f93-test'"))
            assert [tuple(row) for row in marked] == [
                ("copy", dict.fromkeys(("summary", "context_summary", "content"), "unknown"))
            ]
        finally:
            _upgrade("head")
