"""#3068: the point payload carries ``user_fact: true`` only for a valid mark."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from models.memory import Memory
from services.memory_service import build_memory_point
from services.supersede_verify import embedded_text_digest


def _memory(**kw) -> Memory:
    memory = Memory(
        id=uuid4(),
        user_id="u-1",
        workspace_id=uuid4(),
        context_id=uuid4(),
        summary="The user has a knee injury",
        content="Stairs hurt.",
        type="note",
        importance=0.5,
        scope="persistent",
        tags=[],
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
    )
    for key, value in kw.items():
        setattr(memory, key, value)
    return memory


def _digest(memory: Memory) -> str:
    return embedded_text_digest(memory.summary, memory.content)


def test_a_valid_mark_is_carried():
    memory = _memory(user_fact=True)
    memory.user_fact_digest = _digest(memory)
    payload, _, _ = build_memory_point(memory)
    assert payload["user_fact"] is True


def test_no_mark_no_key():
    payload, _, _ = build_memory_point(_memory())
    assert "user_fact" not in payload


def test_false_no_key():
    memory = _memory(user_fact=False)
    memory.user_fact_digest = _digest(memory)
    payload, _, _ = build_memory_point(memory)
    assert "user_fact" not in payload


def test_a_valid_mark_on_a_row_the_mark_never_judges_is_not_carried():
    """A marked row later made a 'time' row or a guardrail (a metadata edit,
    same text) keeps its digest; its rebuilt point leaves the key out."""
    for kw in ({"type": "time"}, {"details": {"tool_trigger": {"tool": "Bash"}}}):
        memory = _memory(user_fact=True, **kw)
        memory.user_fact_digest = _digest(memory)
        payload, _, _ = build_memory_point(memory)
        assert "user_fact" not in payload


def test_a_mark_for_older_text_is_not_carried():
    """An edit while the switch is off, over the cap, after a failed call or by
    a Sleep reindex leaves the old digest: the rebuilt point drops the mark."""
    memory = _memory(user_fact=True, user_fact_digest=embedded_text_digest("old", "text"))
    payload, _, _ = build_memory_point(memory)
    assert "user_fact" not in payload
