"""#3211: the forget texts say what can bring a deleted memory back, not "recoverable".

There is no single-memory restore; ``rollback_session`` restores a forgotten
memory only by undoing the session (or the caller's time window) that forgot it.
"""

from __future__ import annotations

from pathlib import Path

from mcp_server.tools._definitions import get_tool_definitions
from mcp_server.tools._google_profile import GOOGLE_PROSE
from mcp_server.tools.guide import GUIDE_TOPICS


def _core_forget() -> str:
    return next(t for t in get_tool_definitions() if t["name"] == "forget")["description"]


def _google_forget() -> str:
    return GOOGLE_PROSE["forget"][("description",)][1]


def test_no_forget_text_promises_an_unexplained_recovery():
    for text in (_core_forget(), _google_forget(), GUIDE_TOPICS["forget.modes"]):
        assert "recoverable" not in text
        assert "no single-memory restore" in text.lower()
        assert "rollback" in text
        assert "30 days" in text


def test_the_guide_names_the_tool_and_its_limits():
    text = GUIDE_TOPICS["forget.modes"]
    assert "rollback_session" in text
    assert "the session that forgot it" in text
    assert "7 days" in text
    assert "editor" in text


def test_every_forget_text_names_the_time_window_too():
    """A stateless client gets no session_id back; its only way back is the window mode."""
    maintain = (Path(__file__).resolve().parents[3] / "claude-skills" / "maintain.md").read_text(
        encoding="utf-8"
    )
    for text in (_core_forget(), _google_forget(), GUIDE_TOPICS["forget.modes"], maintain):
        assert "time window" in text
