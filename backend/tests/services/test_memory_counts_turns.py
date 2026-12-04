"""#3091: the turn-row class, as SQL text (no database).

1. ``turn_row_predicate()`` and its complement compile to a comparison with
   the value as a SQL literal, not a bind parameter: the planner can then
   prove the predicate of the partial index ``idx_memories_turns_live``.
2. ``TURN_ROWS_LIVE_SQL`` is byte-identical to the predicate of the ORM index
   and to the migration's ``_WHERE``.
3. The count statements stay one-column ``Select``s (two callers run them
   with ``db.scalar``).

The counts themselves run against a database in
``tests/integration/test_memory_counts_turns_db.py``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

from sqlalchemy import Select
from sqlalchemy.dialects import postgresql

from models.memory import (
    MEMORY_TYPE_CONVERSATION,
    TURN_ROWS_LIVE_SQL,
    TURN_SOURCE,
    Memory,
    not_turn_row_predicate,
    turn_row_predicate,
)

_MIGRATION = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "f76_3091_turn_rows_index.py"
)


def _compiled(clause) -> tuple[str, dict]:
    compiled = clause.compile(
        dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
    )
    return str(compiled), dict(compiled.params)


def _migration():
    spec = importlib.util.spec_from_file_location("f76_3091_turn_rows_index", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTheNames:
    def test_the_constants(self):
        assert MEMORY_TYPE_CONVERSATION == "conversation"
        assert TURN_SOURCE == "conversation_turn"
        assert TURN_ROWS_LIVE_SQL == "deleted_at IS NULL AND source = 'conversation_turn'"


class TestPredicates:
    def test_the_inclusion_side_renders_the_value_as_a_literal(self):
        sql, params = _compiled(turn_row_predicate())
        assert sql == "memories.source = 'conversation_turn'"
        assert TURN_SOURCE not in params.values()

    def test_the_exclusion_side_renders_the_value_as_a_literal(self):
        sql, params = _compiled(not_turn_row_predicate())
        assert sql == "memories.source != 'conversation_turn'"
        assert TURN_SOURCE not in params.values()


class TestIndexPredicateParity:
    def test_the_model_index(self):
        index = next(i for i in Memory.__table__.indexes if i.name == "idx_memories_turns_live")
        assert [c.name for c in index.columns] == ["workspace_id", "context_id", "created_at"]
        assert str(index.dialect_options["postgresql"]["where"]) == TURN_ROWS_LIVE_SQL
        assert index.unique is False

    def test_the_migration_literal_is_byte_identical(self):
        module = _migration()
        assert module._WHERE == TURN_ROWS_LIVE_SQL
        assert module._INDEX == "idx_memories_turns_live"
        assert module._TABLE == "memories"


class TestCountStatementShape:
    def test_the_curated_count_is_one_column(self):
        from services.memory_counts import live_memory_count_stmt

        stmt = live_memory_count_stmt(uuid4())
        assert isinstance(stmt, Select)
        assert len(stmt.selected_columns) == 1

    def test_the_turn_count_is_one_column(self):
        from services.memory_counts import live_turn_count_stmt

        stmt = live_turn_count_stmt(uuid4())
        assert isinstance(stmt, Select)
        assert len(stmt.selected_columns) == 1

    def test_the_turn_count_names_the_index_predicate(self):
        """``deleted_at IS NULL`` and the source literal, so the partial index applies."""
        from services.memory_counts import live_turn_count_stmt

        sql, _params = _compiled(live_turn_count_stmt(uuid4()))
        assert "memories.deleted_at IS NULL" in sql
        assert "memories.source = 'conversation_turn'" in sql


def test_the_turns_and_unjudged_count_of_a_context_is_one_statement() -> None:
    """#3098: ``(live, unjudged)`` in one statement on the turn index."""
    from services.memory_counts import turns_in_context_stmt

    sql, _params = _compiled(turns_in_context_stmt(uuid4(), uuid4()))
    assert sql.count("SELECT") == 1
    assert "count(*) FILTER (WHERE memories.user_fact IS NULL)" in sql
    assert "memories.workspace_id = " in sql
    assert "memories.context_id = " in sql
    assert "memories.deleted_at IS NULL" in sql
    assert "memories.source = 'conversation_turn'" in sql
