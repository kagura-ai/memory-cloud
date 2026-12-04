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


# ------------------------------------------------------------ #3098


def _stmt_sql(**kw) -> str:
    from datetime import timedelta
    from uuid import uuid4

    from services.turn_retention import expire_chunk_stmt
    from utils.datetime import utcnow

    now = utcnow()
    base = {
        "workspace_id": uuid4(),
        "context_id": uuid4(),
        "cutoff": now - timedelta(days=30),
        "deleted_at": now,
    }
    base.update(kw)
    return str(expire_chunk_stmt(**base).compile(dialect=postgresql.dialect()))


def test_without_a_hold_or_a_floor_the_chunk_is_the_v0193_one() -> None:
    sql = _stmt_sql()
    assert "memories.user_fact IS NOT NULL" not in sql
    assert "memories.created_at >=" not in sql
    assert "RETURNING memories.id, memories.summary_embedding_id, memories.user_fact" in sql


def test_the_hold_keeps_unjudged_rows_until_their_own_cutoff() -> None:
    from datetime import timedelta

    from utils.datetime import utcnow

    cutoff = utcnow() - timedelta(days=30)
    sql = _stmt_sql(cutoff=cutoff, unjudged_cutoff=cutoff - timedelta(days=7))
    # In the candidates only: a row the catch-up could judge (no verdict,
    # embedded, not suppressed) is removable past the later bound only.
    assert sql.count("memories.user_fact IS NOT NULL OR memories.embedding_status !=") == 1
    # The outer re-check is the plain predicate.
    assert sql.count("memories.user_fact IS NOT true") == 2


def test_an_unjudged_cutoff_equal_to_the_cutoff_adds_no_clause() -> None:
    from datetime import timedelta

    from utils.datetime import utcnow

    cutoff = utcnow() - timedelta(days=30)
    assert "memories.user_fact IS NOT NULL" not in _stmt_sql(cutoff=cutoff, unjudged_cutoff=cutoff)


def test_the_hold_is_only_for_embedded_rows_not_suppressed() -> None:
    from datetime import timedelta
    from uuid import uuid4

    from services.turn_retention import expire_chunk_stmt
    from utils.datetime import utcnow

    cutoff = utcnow() - timedelta(days=30)
    stmt = expire_chunk_stmt(
        workspace_id=uuid4(),
        context_id=uuid4(),
        cutoff=cutoff,
        deleted_at=utcnow(),
        unjudged_cutoff=cutoff - timedelta(days=7),
    )
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "memories.embedding_status != 'success'" in sql
    assert "memories.embedding_suppressed_at IS NOT NULL" in sql


def test_a_floor_starts_the_chunk_where_the_last_one_ended() -> None:
    from utils.datetime import utcnow

    sql = _stmt_sql(floor=utcnow())
    assert sql.count("memories.created_at >=") == 1
    assert "memories.created_at" in sql.split("RETURNING", 1)[1]


def test_the_scope_is_the_contexts_that_hold_live_turns() -> None:
    from services.turn_retention import turn_contexts_stmt

    sql = str(
        turn_contexts_stmt().compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "store_turns_changed_at" not in sql
    assert "contexts.deleted_at IS NULL" in sql
    assert "memories.source = 'conversation_turn'" in sql
    assert "memories.deleted_at IS NULL" in sql
    assert "memories.workspace_id = contexts.workspace_id" in sql
    assert "memories.context_id = contexts.id" in sql
