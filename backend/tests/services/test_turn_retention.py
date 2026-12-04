"""#3091: the retention rule for stored turns, no database.

13. ``removable_predicate()`` names the turn class as a literal and both
    ``NOT EXISTS`` on the edges (one per endpoint, each on its index's columns).
19. ``TurnRetentionResult``: integer counts only, no count of locked rows.
"""

from __future__ import annotations

from dataclasses import asdict, fields

from sqlalchemy.dialects import postgresql

from services.turn_retention import (
    CHUNK,
    RUN_BUDGET_SECONDS,
    TurnRetentionResult,
    removable_predicate,
)


def _sql() -> str:
    return str(
        removable_predicate().compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def test_the_predicate_names_the_class_and_every_protection() -> None:
    sql = _sql()
    assert "memories.source = 'conversation_turn'" in sql
    assert "memories.deleted_at IS NULL" in sql
    assert "memories.user_fact IS NOT true" in sql
    assert "memories.delivery_mode != 'always'" in sql
    assert "tool_trigger" in sql
    assert "memories.type != 'time'" in sql


def test_two_not_exists_one_per_endpoint() -> None:
    sql = _sql()
    assert sql.count("NOT (EXISTS (SELECT") == 2
    assert "neural_memory_edges.src_id = memories.id" in sql
    assert "neural_memory_edges.dst_id = memories.id" in sql
    assert sql.count("neural_memory_edges.workspace_id = memories.workspace_id") == 2
    assert sql.count("neural_memory_edges.context_id = memories.context_id") == 2
    assert sql.count("neural_memory_edges.origin = 'declared'") == 2
    assert sql.count("neural_memory_edges.edge_type = 'supersedes'") == 2


def test_the_result_is_integer_counts() -> None:
    names = [f.name for f in fields(TurnRetentionResult)]
    assert names == ["contexts", "expired", "expired_unjudged", "truncated"]
    assert "skipped_locked" not in names
    assert all(isinstance(v, int) for v in asdict(TurnRetentionResult()).values())


def test_the_bounds() -> None:
    assert (CHUNK, RUN_BUDGET_SECONDS) == (500, 900)
