"""#3076: ``user_fact_mark_state`` in the MCP search-config results.

``update_search_config``'s ``config`` and ``get_context_info``'s
``search_config`` carry the key next to ``llm_selector_effective``: off / on /
plan, and absent (never null) when the plan read failed.
"""

from unittest.mock import AsyncMock, patch

import pytest

from tests.mcp_server.test_llm_selector_config import _call_update, _context_info, _row

_STATE = "services.user_fact_mark_policy.reported_mark_state"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["off", "on", "plan"])
async def test_update_search_config_reports_the_state(state):
    reported = AsyncMock(return_value=state)
    with patch(_STATE, reported):
        payload, _, _, db = await _call_update({"use_rerank": True}, stored=False, owner=True)
    assert payload["config"]["user_fact_mark_state"] == state
    assert reported.await_args.args[0] is db


@pytest.mark.asyncio
async def test_update_search_config_omits_an_undetermined_state():
    with patch(_STATE, AsyncMock(return_value=None)):
        payload, _, _, _ = await _call_update({"use_rerank": True}, stored=False, owner=True)
    assert payload["status"] == "success"
    assert "user_fact_mark_state" not in payload["config"]


@pytest.mark.asyncio
async def test_update_search_config_with_the_mark_off_reports_off():
    # The default deployment: the mark is off, no query.
    payload, _, _, _ = await _call_update({"use_rerank": True}, stored=False, owner=True)
    assert payload["config"]["user_fact_mark_state"] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["off", "on", "plan"])
async def test_get_context_info_reports_the_state(state):
    with patch(_STATE, AsyncMock(return_value=state)):
        config, _ = await _context_info(_row(False))
    assert config["user_fact_mark_state"] == state


@pytest.mark.asyncio
async def test_get_context_info_omits_an_undetermined_state():
    with patch(_STATE, AsyncMock(return_value=None)):
        config, _ = await _context_info(_row(False))
    assert "user_fact_mark_state" not in config
    assert config["llm_selector_effective"] is False


def test_the_returns_lists_name_the_key():
    from mcp_server.tools._definitions import get_tool_definitions
    from mcp_server.tools.guide import GUIDE_TOPICS

    tool = next(t for t in get_tool_definitions() if t["name"] == "update_search_config")
    assert "user_facts_lane, user_fact_mark_state?}" in tool["description"]
    assert "user_facts_lane, user_fact_mark_state?}" in GUIDE_TOPICS["get_context_info.returns"]
