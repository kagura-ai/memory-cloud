"""#3211, #3216: the forget texts say how a deleted memory comes back.

``restore_memory(memory_id)`` brings one memory back until the purge, without
its graph edges; ``rollback_session`` still undoes a whole session (or the
caller's writes in a time window). #3235: the call's context does not filter
a by-id forget.
"""

from __future__ import annotations

from pathlib import Path

from mcp_server.tools._definitions import get_tool_definitions
from mcp_server.tools._google_profile import GOOGLE_PROSE
from mcp_server.tools.guide import GUIDE_TOPICS
from services.memory_restore import RESTORE_REFUSAL_REASONS


def _core(name: str) -> str:
    return next(t for t in get_tool_definitions() if t["name"] == name)["description"]


def _google(name: str) -> str:
    return GOOGLE_PROSE[name][("description",)][1]


def _param(name: str, param: str) -> str:
    tool = next(t for t in get_tool_definitions() if t["name"] == name)
    return tool["inputSchema"]["properties"][param]["description"]


def _google_param(name: str, param: str) -> str:
    return GOOGLE_PROSE[name][("inputSchema", "properties", param, "description")][1]


def _maintain() -> str:
    return (
        Path(__file__).resolve().parents[3]
        / "plugins"
        / "kagura-memory-claude"
        / "skills"
        / "maintain"
        / "SKILL.md"
    ).read_text(encoding="utf-8")


def test_no_forget_text_promises_an_unexplained_recovery():
    for text in (_core("forget"), _google("forget"), GUIDE_TOPICS["forget.modes"]):
        assert "recoverable" not in text
        assert "no single-memory restore" not in text.lower()
        assert "30 days" in text
    assert "restore_memory(memory_id)" in _core("forget")
    assert "restored" in _google("forget")


def test_every_restore_text_says_the_edges_do_not_come_back():
    for text in (_core("forget"), _google("forget"), _core("restore_memory")):
        assert "edges" in text or "links" in text
    for text in (_core("restore_memory"), _google("restore_memory")):
        assert "superseded" in text
        assert "restored=false" in text


def test_the_guide_names_the_tool_its_reasons_and_rollback():
    text = GUIDE_TOPICS["forget.modes"]
    assert "restore_memory(memory_id)" in text
    assert "restored=false" in text
    for reason in RESTORE_REFUSAL_REASONS:
        assert reason in text
    assert "superseded" in text and "create_edge(edge_type='supersedes'" in text
    assert "rollback_session" in text and "7 days" in text and "time window" in text
    assert "a rollback does not undo a restore" in text


def test_the_forget_texts_say_a_context_does_not_filter_ids():
    """#3235: the call's context does not filter a by-id forget, and the
    reply names it in context_mismatch when the memory was elsewhere."""
    for text in (_param("forget", "context_id"), _google_param("forget", "context_id")):
        assert "does not filter memory_id / memory_ids" in text
    text = GUIDE_TOPICS["forget.modes"]
    assert "context_mismatch: {call_context_id, call_context_name}" in text
    assert "passed or defaulted" in text and "only on such deleted rows" in text
    flat = " ".join(text.split())
    assert "context_id, context_name, context_mismatch?}" in flat
    assert "context_name?, context_mismatch?, error?, message?}]" in flat


def test_the_maintain_skill_names_the_restore():
    assert "restore_memory(memory_id=" in _maintain()
