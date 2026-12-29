"""``bootstrap``'s description names the first step for an unknown id (#3368).

``context_id`` is optional in the schema because a connection default can fill
it, so the text says what a caller without the id does first and when the
argument may be left out. The google, microsoft and muse views serve their own
text, which names no other tool.
"""

from __future__ import annotations

import pytest

from mcp_server.tools import get_tool_definitions
from mcp_server.tools._google_profile import GOOGLE_PROSE
from mcp_server.tools._profiles import select_tool_definitions


def _bootstrap(tools: list[dict]) -> dict:
    return next(tool for tool in tools if tool["name"] == "bootstrap")


def test_the_description_names_list_contexts_and_when_the_id_can_be_omitted():
    tool = _bootstrap(get_tool_definitions())

    assert "list_contexts() first" in tool["description"]
    assert "omit it only when the connection has a default context" in tool["description"]
    # A connection with a default may still leave the argument out.
    assert tool["inputSchema"]["required"] == []


@pytest.mark.parametrize("profile", ["google", "microsoft", "muse"])
def test_the_views_with_their_own_text_do_not_carry_the_sentence(profile):
    tool = _bootstrap(select_tool_definitions(f"profile={profile}".encode()))

    assert tool["description"] == GOOGLE_PROSE["bootstrap"][("description",)][1]
    assert "list_contexts" not in tool["description"]
    assert "default context" not in tool["description"]
